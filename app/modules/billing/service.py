"""
Billing Service & Centralized Subscription State Machine.

Responsibilities:
- Public plan catalog listing (currency-filtered, active & public only).
- Checkout orchestration (new subscription, trial start/conversion, immediate upgrade,
  scheduled interval change, top-up purchase) via normalized PaymentProvider.
- Scheduled downgrades and period-end cancellations (with cancellation precedence).
- Normalized billing webhook ingestion, deduplication, out-of-order protection, and retries.
- Superadmin manual subscription & entitlement override administration with audit logs.
- Scheduled expiration and pending plan-change jobs.

All subscription state transitions occur exclusively here inside PostgreSQL transactions,
followed by post-commit Redis entitlement cache invalidation.
"""

from __future__ import annotations

import calendar
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.core.database import get_pool, transaction
from app.core.enum.billing import (
    BillingEventType,
    BillingInterval,
    BillingWebhookStatus,
    Currency,
    FeatureType,
    OverrideSourceType,
    OverrideType,
    PaymentProviderType,
    SubscriptionStatus,
    TopupPurchaseStatus,
)
from app.core.exceptions import (
    AppException,
    BadRequestException,
    ConflictException,
    InvalidStateTransitionException,
    NotFoundException,
    SubscriptionRequiredException,
    WebhookSignatureException,
)
from app.integrations.payments.base import (
    CheckoutRequestContext,
    NormalizedBillingEvent,
)
from app.integrations.payments.registry import get_payment_provider
from app.modules.billing import repository as repo
from app.modules.billing.schemas import (
    AdminBillingAssignRequest,
    AdminBillingAssignResponse,
    CancelResponse,
    CheckoutRequest,
    CheckoutResponse,
    DowngradeRequest,
    DowngradeResponse,
    PlanCatalogItem,
    PlanEntitlementResponse,
    PlanPriceResponse,
    WebhookProcessResponse,
)
from app.modules.entitlements import cache as entitlement_cache
from app.modules.entitlements.service import evaluate_subscription_eligibility

logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("dmroot.audit")


def _utc_now(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def advance_billing_period(
    start: datetime,
    interval: BillingInterval,
    *,
    trial_days: int | None = None,
) -> datetime:
    """Calculate the next period end cleanly for monthly, yearly, or custom intervals."""
    if trial_days is not None:
        return start + timedelta(days=trial_days)

    if interval is BillingInterval.MONTHLY:
        month = start.month + 1
        year = start.year
        if month > 12:
            month = 1
            year += 1
        day = min(start.day, calendar.monthrange(year, month)[1])
        return start.replace(year=year, month=month, day=day)

    if interval is BillingInterval.YEARLY:
        year = start.year + 1
        day = min(start.day, calendar.monthrange(year, start.month)[1])
        return start.replace(year=year, day=day)

    # Custom defaults to 30 days unless explicitly specified by admin.
    return start + timedelta(days=30)


class BillingService:
    """Authoritative billing and subscription lifecycle manager."""

    # ------------------------------------------------------------------
    # 1. Public Plans Catalog
    # ------------------------------------------------------------------

    async def list_public_plans(
        self,
        *,
        currency: Currency | None = None,
    ) -> list[PlanCatalogItem]:
        db = get_pool()
        plans = await repo.list_public_plans(db)
        plan_ids = [row["id"] for row in plans]
        if not plan_ids:
            return []

        prices_rows = await repo.list_active_prices_for_plans(
            db,
            plan_ids=plan_ids,
            currency=currency.value if currency is not None else None,
        )
        ent_rows = await repo.list_entitlements_for_plans(db, plan_ids=plan_ids)

        prices_by_plan: dict[UUID, list[PlanPriceResponse]] = {}
        for row in prices_rows:
            prices_by_plan.setdefault(row["plan_id"], []).append(
                PlanPriceResponse(
                    id=row["id"],
                    currency=Currency(row["currency"]),
                    amount=int(row["amount"]),
                    billing_interval=BillingInterval(row["billing_interval"]),
                    provider=PaymentProviderType(row["provider"]),
                )
            )

        ents_by_plan: dict[UUID, list[PlanEntitlementResponse]] = {}
        for row in ent_rows:
            limit_val = row["limit_value"]
            ents_by_plan.setdefault(row["plan_id"], []).append(
                PlanEntitlementResponse(
                    feature_code=row["feature_code"],
                    feature_name=row["feature_name"],
                    feature_description=row["feature_description"],
                    feature_type=FeatureType(row["feature_type"]),
                    limit_value=int(limit_val) if limit_val is not None else None,
                    is_unlimited=limit_val is None,
                )
            )

        result: list[PlanCatalogItem] = []
        for plan in plans:
            plan_prices = prices_by_plan.get(plan["id"], [])
            if currency is not None and not plan_prices:
                continue
            result.append(
                PlanCatalogItem(
                    id=plan["id"],
                    code=plan["code"],
                    name=plan["name"],
                    description=plan["description"],
                    prices=plan_prices,
                    entitlements=ents_by_plan.get(plan["id"], []),
                )
            )
        return result

    # ------------------------------------------------------------------
    # 2. Checkout (New Subscription, Trial, Upgrade, Interval Change, Top-up)
    # ------------------------------------------------------------------

    async def checkout(
        self,
        org_id: UUID,
        payload: CheckoutRequest,
        *,
        now: datetime | None = None,
    ) -> CheckoutResponse:
        current_time = _utc_now(now)
        if payload.checkout_type == "topup":
            return await self._checkout_topup(org_id, payload, now=current_time)
        return await self._checkout_subscription(org_id, payload, now=current_time)

    async def _checkout_subscription(
        self,
        org_id: UUID,
        payload: CheckoutRequest,
        *,
        now: datetime,
    ) -> CheckoutResponse:
        assert payload.plan_price_id is not None
        db = get_pool()

        price = await repo.get_plan_price_with_plan(db, payload.plan_price_id)
        if price is None:
            raise NotFoundException("Selected plan price not found")
        if not price["price_is_active"] or not price["plan_is_active"]:
            raise BadRequestException("Selected plan or price is not active")

        is_trial_plan = price["plan_code"] == "free_trial" or payload.start_trial
        if not price["plan_is_public"] and price["plan_code"] != "free_trial":
            raise BadRequestException("Selected plan is not available for self-serve checkout")

        price_provider = PaymentProviderType(price["provider"])
        configured_provider = PaymentProviderType(settings.payment_provider)
        if price_provider is not configured_provider:
            raise BadRequestException(
                f"Selected price provider '{price_provider.value}' does not match active provider '{configured_provider.value}'"
            )

        provider = get_payment_provider(price_provider)
        context = CheckoutRequestContext(
            org_id=org_id,
            checkout_type="subscription",
            amount=int(price["amount"]),
            currency=Currency(price["currency"]),
            idempotency_key=payload.idempotency_key,
            plan_id=price["plan_id"],
            plan_code=price["plan_code"],
            plan_price_id=price["id"],
            billing_interval=BillingInterval(price["billing_interval"]),
            provider_price_id=price["provider_price_id"],
            start_trial=is_trial_plan,
        )

        # Idempotency pre-check for subscription checkout using deterministic provider id.
        provider_result = await provider.create_checkout(context)

        if not provider_result.bypassed:
            return CheckoutResponse(
                status=provider_result.status,
                bypassed=False,
                checkout_type="subscription",
                checkout_url=provider_result.checkout_url,
                plan_code=price["plan_code"],
                currency=Currency(price["currency"]),
                amount=int(price["amount"]),
            )

        scheduled_for_next_renewal = False
        async with transaction() as conn:
            # Idempotent retry hit: same checkout already activated.
            if provider_result.provider_subscription_id is not None:
                existing_by_key = await repo.get_subscription_by_org_and_provider_id(
                    conn,
                    org_id=org_id,
                    provider=provider.provider_type.value,
                    provider_subscription_id=provider_result.provider_subscription_id,
                )
                if existing_by_key is not None:
                    return CheckoutResponse(
                        status="activated",
                        bypassed=True,
                        checkout_type="subscription",
                        subscription_id=existing_by_key["id"],
                        plan_code=existing_by_key["plan_code"],
                        subscription_status=SubscriptionStatus(
                            existing_by_key["status"]
                        ),
                        currency=Currency(existing_by_key["currency"]),
                        amount=int(existing_by_key["amount"]),
                    )

            current = await repo.lock_current_subscription(conn, org_id)

            # Expire stale current record inline if its period/grace already elapsed.
            if current is not None:
                is_eligible, _, _ = evaluate_subscription_eligibility(current, now=now)
                if not is_eligible:
                    end_status = (
                        SubscriptionStatus.CANCELED.value
                        if current["status"] == SubscriptionStatus.ACTIVE.value
                        and current["cancel_at_period_end"]
                        else SubscriptionStatus.EXPIRED.value
                    )
                    await repo.transition_subscription_status(
                        conn,
                        subscription_id=current["id"],
                        status=end_status,
                        clear_pending=True,
                    )
                    current = None

            new_interval = BillingInterval(price["billing_interval"])
            target_status = (
                SubscriptionStatus.TRIALING.value
                if is_trial_plan
                else SubscriptionStatus.ACTIVE.value
            )

            if current is None:
                period_end = advance_billing_period(
                    now,
                    new_interval,
                    trial_days=settings.billing_trial_days if is_trial_plan else None,
                )
                sub = await repo.insert_subscription(
                    conn,
                    org_id=org_id,
                    plan_id=price["plan_id"],
                    plan_price_id=price["id"],
                    status=target_status,
                    provider=provider.provider_type.value,
                    provider_subscription_id=provider_result.provider_subscription_id,
                    currency=price["currency"],
                    amount=int(price["amount"]),
                    current_period_start=now,
                    current_period_end=period_end,
                )
            elif current["status"] == SubscriptionStatus.TRIALING.value:
                if is_trial_plan:
                    raise ConflictException("Organization already has an active trial")
                # Trial conversion -> active paid subscription with fresh billing period.
                period_end = advance_billing_period(now, new_interval)
                sub = await repo.update_subscription_upgrade_or_convert(
                    conn,
                    subscription_id=current["id"],
                    plan_id=price["plan_id"],
                    plan_price_id=price["id"],
                    status=SubscriptionStatus.ACTIVE.value,
                    provider=provider.provider_type.value,
                    provider_subscription_id=provider_result.provider_subscription_id,
                    currency=price["currency"],
                    amount=int(price["amount"]),
                    current_period_start=now,
                    current_period_end=period_end,
                )
            else:
                # Active or past_due existing subscription.
                if is_trial_plan:
                    raise InvalidStateTransitionException(
                        "Cannot start a trial on an already subscribed organization"
                    )

                if (
                    current["plan_id"] == price["plan_id"]
                    and current["plan_price_id"] == price["id"]
                ):
                    if current["status"] == SubscriptionStatus.PAST_DUE.value:
                        # Payment recovery on same plan.
                        sub = await repo.transition_subscription_status(
                            conn,
                            subscription_id=current["id"],
                            status=SubscriptionStatus.ACTIVE.value,
                        )
                    else:
                        return CheckoutResponse(
                            status="activated",
                            bypassed=True,
                            checkout_type="subscription",
                            subscription_id=current["id"],
                            plan_code=current["plan_code"],
                            subscription_status=SubscriptionStatus(current["status"]),
                            currency=Currency(current["currency"]),
                            amount=int(current["amount"]),
                        )
                else:
                    current_interval = (
                        BillingInterval(current["billing_interval"])
                        if current["billing_interval"] is not None
                        else BillingInterval.CUSTOM
                    )

                    # Section 6.E: billing interval changes schedule for next renewal.
                    if current_interval is not new_interval:
                        if current["cancel_at_period_end"]:
                            raise InvalidStateTransitionException(
                                "Cannot schedule a billing interval change while cancellation is pending"
                            )
                        sub = await repo.set_subscription_pending_plan(
                            conn,
                            subscription_id=current["id"],
                            pending_plan_id=price["plan_id"],
                            pending_plan_price_id=price["id"],
                        )
                        scheduled_for_next_renewal = True
                    elif (
                        current["currency"] == price["currency"]
                        and int(price["amount"]) < int(current["amount"])
                    ):
                        raise BadRequestException(
                            "Downgrades must be scheduled using the downgrade endpoint"
                        )
                    else:
                        # Immediate upgrade (same interval): keep existing current_period_end.
                        sub = await repo.update_subscription_upgrade_or_convert(
                            conn,
                            subscription_id=current["id"],
                            plan_id=price["plan_id"],
                            plan_price_id=price["id"],
                            status=SubscriptionStatus.ACTIVE.value,
                            provider=provider.provider_type.value,
                            provider_subscription_id=provider_result.provider_subscription_id,
                            currency=price["currency"],
                            amount=int(price["amount"]),
                            current_period_start=current["current_period_start"],
                            current_period_end=current["current_period_end"],
                        )

        await entitlement_cache.invalidate_org_entitlements(org_id)

        return CheckoutResponse(
            status="scheduled" if scheduled_for_next_renewal else "activated",
            bypassed=True,
            checkout_type="subscription",
            subscription_id=sub["id"],
            plan_code=price["plan_code"],
            subscription_status=SubscriptionStatus(sub["status"]),
            currency=Currency(price["currency"]),
            amount=int(price["amount"]),
            scheduled_for_next_renewal=scheduled_for_next_renewal,
        )

    async def _checkout_topup(
        self,
        org_id: UUID,
        payload: CheckoutRequest,
        *,
        now: datetime,
    ) -> CheckoutResponse:
        assert payload.topup_product_id is not None
        db = get_pool()

        product = await repo.get_topup_product_by_id(db, payload.topup_product_id)
        if product is None:
            raise NotFoundException("Top-up product not found")
        if not product["is_active"]:
            raise BadRequestException("Selected top-up product is not active")
        if product["feature_type"] != FeatureType.METERED.value:
            raise BadRequestException("Top-up product must reference a metered feature")

        product_provider = PaymentProviderType(product["provider"])
        configured_provider = PaymentProviderType(settings.payment_provider)
        if product_provider is not configured_provider:
            raise BadRequestException(
                f"Top-up provider '{product_provider.value}' does not match active provider '{configured_provider.value}'"
            )

        # Create or reuse pending purchase atomically.
        async with transaction() as conn:
            existing = await repo.get_topup_purchase_by_idempotency(
                conn,
                org_id=org_id,
                idempotency_key=payload.idempotency_key,
            )
            if existing is not None:
                return CheckoutResponse(
                    status=(
                        "activated"
                        if existing["status"] == TopupPurchaseStatus.PAID.value
                        else existing["status"]
                    ),
                    bypassed=True,
                    checkout_type="topup",
                    topup_purchase_id=existing["id"],
                    topup_status=TopupPurchaseStatus(existing["status"]),
                    currency=Currency(existing["currency"]),
                    amount=int(existing["amount"]),
                )

            sub = await repo.lock_current_subscription(conn, org_id)
            is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=now)
            if (
                not is_eligible
                or sub is None
                or sub["status"] != SubscriptionStatus.ACTIVE.value
            ):
                raise SubscriptionRequiredException(
                    "An active paid subscription is required to purchase top-ups"
                )

            purchase = await repo.insert_topup_purchase(
                conn,
                org_id=org_id,
                topup_product_id=product["id"],
                provider=product_provider.value,
                idempotency_key=payload.idempotency_key,
                quantity=int(product["quantity"]),
                amount=int(product["amount"]),
                currency=product["currency"],
                expires_at=sub["current_period_end"],
            )
            if purchase is None:
                purchase = await repo.get_topup_purchase_by_idempotency(
                    conn,
                    org_id=org_id,
                    idempotency_key=payload.idempotency_key,
                )
                assert purchase is not None
                return CheckoutResponse(
                    status=(
                        "activated"
                        if purchase["status"] == TopupPurchaseStatus.PAID.value
                        else purchase["status"]
                    ),
                    bypassed=True,
                    checkout_type="topup",
                    topup_purchase_id=purchase["id"],
                    topup_status=TopupPurchaseStatus(purchase["status"]),
                    currency=Currency(purchase["currency"]),
                    amount=int(purchase["amount"]),
                )

        provider = get_payment_provider(product_provider)
        provider_result = await provider.create_checkout(
            CheckoutRequestContext(
                org_id=org_id,
                checkout_type="topup",
                amount=int(product["amount"]),
                currency=Currency(product["currency"]),
                idempotency_key=payload.idempotency_key,
                topup_product_id=product["id"],
                topup_purchase_id=purchase["id"],
                provider_product_id=product["provider_product_id"],
            )
        )

        if not provider_result.bypassed:
            return CheckoutResponse(
                status=provider_result.status,
                bypassed=False,
                checkout_type="topup",
                topup_purchase_id=purchase["id"],
                checkout_url=provider_result.checkout_url,
                topup_status=TopupPurchaseStatus.PENDING,
                currency=Currency(product["currency"]),
                amount=int(product["amount"]),
            )

        completed = await self.complete_topup_purchase(
            purchase_id=purchase["id"],
            provider_payment_id=provider_result.provider_payment_id,
            now=now,
        )
        return CheckoutResponse(
            status="activated",
            bypassed=True,
            checkout_type="topup",
            topup_purchase_id=completed["id"],
            topup_status=TopupPurchaseStatus(completed["status"]),
            currency=Currency(completed["currency"]),
            amount=int(completed["amount"]),
        )

    # ------------------------------------------------------------------
    # 3. Downgrade & Cancellation (With Deterministic Precedence)
    # ------------------------------------------------------------------

    async def schedule_downgrade(
        self,
        org_id: UUID,
        payload: DowngradeRequest,
        *,
        now: datetime | None = None,
    ) -> DowngradeResponse:
        current_time = _utc_now(now)

        async with transaction() as conn:
            sub = await repo.lock_current_subscription(conn, org_id)
            is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
            if not is_eligible or sub is None:
                raise SubscriptionRequiredException(
                    "An active subscription is required to schedule a downgrade"
                )
            if sub["status"] != SubscriptionStatus.ACTIVE.value:
                raise InvalidStateTransitionException(
                    f"Cannot schedule downgrade while subscription is '{sub['status']}'"
                )

            # Section 6.F: Cancellation takes precedence over pending downgrade.
            if sub["cancel_at_period_end"]:
                raise InvalidStateTransitionException(
                    "Cannot schedule downgrade while subscription cancellation is pending"
                )

            target_price = await repo.get_plan_price_with_plan(
                conn, payload.target_plan_price_id
            )
            if target_price is None:
                raise NotFoundException("Target plan price not found")
            if (
                not target_price["price_is_active"]
                or not target_price["plan_is_active"]
                or not target_price["plan_is_public"]
            ):
                raise BadRequestException(
                    "Target plan or price is not active and publicly available"
                )

            if (
                sub["plan_id"] == target_price["plan_id"]
                and sub["plan_price_id"] == target_price["id"]
            ):
                raise BadRequestException(
                    "Organization is already on the selected plan and price"
                )

            current_interval = (
                BillingInterval(sub["billing_interval"])
                if sub["billing_interval"] is not None
                else BillingInterval.CUSTOM
            )
            if (
                BillingInterval(target_price["billing_interval"]) is current_interval
                and target_price["currency"] == sub["currency"]
                and int(target_price["amount"]) > int(sub["amount"])
            ):
                raise BadRequestException(
                    "Higher-priced plans on the same interval must use /checkout for immediate upgrade"
                )

            # Idempotent if the exact same downgrade is already scheduled.
            if (
                sub["pending_plan_id"] == target_price["plan_id"]
                and sub["pending_plan_price_id"] == target_price["id"]
            ):
                return DowngradeResponse(
                    subscription_id=sub["id"],
                    current_plan_id=sub["plan_id"],
                    current_plan_code=sub["plan_code"],
                    pending_plan_id=target_price["plan_id"],
                    pending_plan_code=target_price["plan_code"],
                    pending_plan_price_id=target_price["id"],
                    effective_at=sub["current_period_end"],
                )

            updated = await repo.set_subscription_pending_plan(
                conn,
                subscription_id=sub["id"],
                pending_plan_id=target_price["plan_id"],
                pending_plan_price_id=target_price["id"],
            )

        await entitlement_cache.invalidate_org_entitlements(org_id)

        return DowngradeResponse(
            subscription_id=updated["id"],
            current_plan_id=updated["plan_id"],
            current_plan_code=updated["plan_code"],
            pending_plan_id=target_price["plan_id"],
            pending_plan_code=target_price["plan_code"],
            pending_plan_price_id=target_price["id"],
            effective_at=updated["current_period_end"],
        )

    async def schedule_cancellation(
        self,
        org_id: UUID,
        *,
        now: datetime | None = None,
    ) -> CancelResponse:
        current_time = _utc_now(now)

        async with transaction() as conn:
            sub = await repo.lock_current_subscription(conn, org_id)
            is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
            if not is_eligible or sub is None:
                raise SubscriptionRequiredException(
                    "No active subscription found to cancel"
                )

            # Idempotent: repeated cancel preserves original canceled_at timestamp.
            if sub["cancel_at_period_end"]:
                return CancelResponse(
                    subscription_id=sub["id"],
                    status=SubscriptionStatus(sub["status"]),
                    cancel_at_period_end=True,
                    canceled_at=sub["canceled_at"],
                    current_period_end=sub["current_period_end"],
                )

            provider = get_payment_provider(sub["provider"])
            await provider.cancel_subscription(
                provider_subscription_id=sub["provider_subscription_id"],
                org_id=org_id,
            )

            # Clears pending_plan_id / pending_plan_price_id (cancellation wins).
            updated = await repo.schedule_subscription_cancel(
                conn,
                subscription_id=sub["id"],
                canceled_at=current_time,
            )

        await entitlement_cache.invalidate_org_entitlements(org_id)

        return CancelResponse(
            subscription_id=updated["id"],
            status=SubscriptionStatus(updated["status"]),
            cancel_at_period_end=bool(updated["cancel_at_period_end"]),
            canceled_at=updated["canceled_at"],
            current_period_end=updated["current_period_end"],
        )

    # ------------------------------------------------------------------
    # 4. Centralized State Machine Transitions (Webhooks, Top-ups, Jobs)
    # ------------------------------------------------------------------

    async def complete_topup_purchase(
        self,
        *,
        purchase_id: UUID,
        provider_payment_id: str | None = None,
        now: datetime | None = None,
    ) -> Mapping[str, Any]:
        """Atomically mark a top-up purchase paid and grant exactly one add override."""
        current_time = _utc_now(now)

        async with transaction() as conn:
            purchase = await self._complete_topup_in_tx(
                conn,
                purchase_id=purchase_id,
                provider_payment_id=provider_payment_id,
                now=current_time,
            )
            org_id = purchase["org_id"]

        await entitlement_cache.invalidate_org_entitlements(org_id)
        return purchase

    async def _complete_topup_in_tx(
        self,
        conn,
        *,
        purchase_id: UUID,
        provider_payment_id: str | None,
        now: datetime,
    ) -> Mapping[str, Any]:
        purchase = await repo.lock_topup_purchase_by_id(conn, purchase_id)
        if purchase is None:
            raise NotFoundException("Top-up purchase not found")

        status = TopupPurchaseStatus(purchase["status"])
        if status is TopupPurchaseStatus.PAID:
            return purchase
        if status is TopupPurchaseStatus.REFUNDED:
            raise InvalidStateTransitionException(
                "Cannot mark a refunded top-up purchase as paid"
            )

        expires_at = purchase["expires_at"]
        if expires_at is None:
            sub = await repo.lock_current_subscription(conn, purchase["org_id"])
            if sub is not None:
                expires_at = sub["current_period_end"]

        updated = await repo.update_topup_purchase_status(
            conn,
            purchase_id=purchase["id"],
            status=TopupPurchaseStatus.PAID.value,
            provider_payment_id=provider_payment_id,
            expires_at=expires_at,
        )

        # Unique index on (org_id, feature_code, 'topup', source_reference_id) guarantees 1 grant.
        await repo.insert_entitlement_override(
            conn,
            org_id=updated["org_id"],
            feature_code=updated["feature_code"],
            override_type=OverrideType.ADD.value,
            value=int(updated["quantity"]),
            priority=0,
            reason=f"Top-up purchase {updated['id']}",
            source_type=OverrideSourceType.TOPUP.value,
            source_reference_id=str(updated["id"]),
            expires_at=updated["expires_at"],
        )
        return updated

    async def refund_topup_purchase(
        self,
        *,
        purchase_id: UUID,
        now: datetime | None = None,
    ) -> Mapping[str, Any]:
        """Safe refund reversal: mark purchase refunded and immediately expire its grant."""
        current_time = _utc_now(now)
        async with transaction() as conn:
            purchase = await self._refund_topup_in_tx(
                conn,
                purchase_id=purchase_id,
                now=current_time,
            )
            org_id = purchase["org_id"]

        await entitlement_cache.invalidate_org_entitlements(org_id)
        return purchase

    async def _refund_topup_in_tx(
        self,
        conn,
        *,
        purchase_id: UUID,
        now: datetime,
    ) -> Mapping[str, Any]:
        purchase = await repo.lock_topup_purchase_by_id(conn, purchase_id)
        if purchase is None:
            raise NotFoundException("Top-up purchase not found")

        status = TopupPurchaseStatus(purchase["status"])
        if status is TopupPurchaseStatus.REFUNDED:
            return purchase
        if status is not TopupPurchaseStatus.PAID:
            raise InvalidStateTransitionException(
                f"Only paid top-up purchases can be refunded (current='{status.value}')"
            )

        updated = await repo.update_topup_purchase_status(
            conn,
            purchase_id=purchase["id"],
            status=TopupPurchaseStatus.REFUNDED.value,
        )
        await repo.expire_topup_override(
            conn,
            org_id=updated["org_id"],
            topup_purchase_id=updated["id"],
            now=now,
        )
        return updated

    async def _apply_normalized_event_in_tx(
        self,
        conn,
        *,
        event: NormalizedBillingEvent,
        now: datetime,
    ) -> UUID | None:
        """
        Execute the normalized billing event inside an open DB transaction.
        Returns affected org_id for post-commit cache invalidation.
        """
        etype = event.event_type

        if etype in (BillingEventType.TOPUP_PAID, BillingEventType.TOPUP_REFUNDED):
            purchase = None
            if event.topup_purchase_id is not None:
                purchase = await repo.lock_topup_purchase_by_id(
                    conn, event.topup_purchase_id
                )
            elif event.provider_payment_id is not None:
                purchase = await repo.lock_topup_purchase_by_provider_payment_id(
                    conn,
                    provider=event.provider.value,
                    provider_payment_id=event.provider_payment_id,
                )
            if purchase is None:
                raise NotFoundException("Top-up purchase referenced by webhook not found")

            if etype is BillingEventType.TOPUP_PAID:
                updated = await self._complete_topup_in_tx(
                    conn,
                    purchase_id=purchase["id"],
                    provider_payment_id=event.provider_payment_id,
                    now=now,
                )
            else:
                updated = await self._refund_topup_in_tx(
                    conn,
                    purchase_id=purchase["id"],
                    now=now,
                )
            return updated["org_id"]

        # Subscription events: locate subscription by provider_subscription_id or org_id.
        sub = None
        if event.provider_subscription_id is not None:
            sub = await repo.lock_subscription_by_provider_id(
                conn,
                provider=event.provider.value,
                provider_subscription_id=event.provider_subscription_id,
            )
        if sub is None and event.org_id is not None:
            sub = await repo.lock_current_subscription(conn, event.org_id)

        if etype is BillingEventType.SUBSCRIPTION_ACTIVATED:
            if sub is not None:
                if sub["status"] == SubscriptionStatus.ACTIVE.value:
                    return sub["org_id"]
                if sub["status"] in (
                    SubscriptionStatus.TRIALING.value,
                    SubscriptionStatus.PAST_DUE.value,
                ):
                    await repo.transition_subscription_status(
                        conn,
                        subscription_id=sub["id"],
                        status=SubscriptionStatus.ACTIVE.value,
                        current_period_start=event.period_start,
                        current_period_end=event.period_end,
                    )
                    return sub["org_id"]
                raise InvalidStateTransitionException(
                    f"Cannot activate subscription in status '{sub['status']}'"
                )

            if event.org_id is None or event.plan_price_id is None:
                raise BadRequestException(
                    "subscription.activated requires org_id and plan_price_id when no subscription exists"
                )
            price = await repo.get_plan_price_with_plan(conn, event.plan_price_id)
            if price is None or not price["price_is_active"] or not price["plan_is_active"]:
                raise BadRequestException("Invalid or inactive plan_price_id in webhook")

            p_start = event.period_start or now
            p_end = event.period_end or advance_billing_period(
                p_start, BillingInterval(price["billing_interval"])
            )
            created = await repo.insert_subscription(
                conn,
                org_id=event.org_id,
                plan_id=price["plan_id"],
                plan_price_id=price["id"],
                status=SubscriptionStatus.ACTIVE.value,
                provider=event.provider.value,
                provider_subscription_id=event.provider_subscription_id,
                currency=price["currency"],
                amount=int(price["amount"]),
                current_period_start=p_start,
                current_period_end=p_end,
            )
            return created["org_id"]

        if sub is None:
            raise NotFoundException("Subscription referenced by webhook not found")

        current_status = SubscriptionStatus(sub["status"])

        if etype is BillingEventType.SUBSCRIPTION_RENEWED:
            if current_status in (
                SubscriptionStatus.CANCELED,
                SubscriptionStatus.EXPIRED,
            ):
                raise InvalidStateTransitionException(
                    f"Cannot renew subscription in terminal status '{current_status.value}'"
                )
            if sub["cancel_at_period_end"]:
                await repo.transition_subscription_status(
                    conn,
                    subscription_id=sub["id"],
                    status=SubscriptionStatus.CANCELED.value,
                    clear_pending=True,
                )
                return sub["org_id"]

            # Apply pending downgrade if present, else renew current plan.
            target_plan_id = sub["plan_id"]
            target_price_id = sub["plan_price_id"]
            target_currency = sub["currency"]
            target_amount = int(sub["amount"])
            target_interval = (
                BillingInterval(sub["billing_interval"])
                if sub["billing_interval"] is not None
                else BillingInterval.MONTHLY
            )

            if sub["pending_plan_price_id"] is not None:
                pending_price = await repo.get_plan_price_with_plan(
                    conn, sub["pending_plan_price_id"]
                )
                if pending_price is not None:
                    target_plan_id = pending_price["plan_id"]
                    target_price_id = pending_price["id"]
                    target_currency = pending_price["currency"]
                    target_amount = int(pending_price["amount"])
                    target_interval = BillingInterval(pending_price["billing_interval"])

            new_start = event.period_start or sub["current_period_end"]
            new_end = event.period_end or advance_billing_period(
                new_start, target_interval
            )
            await repo.renew_and_apply_plan(
                conn,
                subscription_id=sub["id"],
                plan_id=target_plan_id,
                plan_price_id=target_price_id,
                currency=target_currency,
                amount=target_amount,
                new_period_start=new_start,
                new_period_end=new_end,
            )
            return sub["org_id"]

        if etype is BillingEventType.SUBSCRIPTION_PAST_DUE:
            if current_status is SubscriptionStatus.PAST_DUE:
                return sub["org_id"]
            if current_status in (
                SubscriptionStatus.CANCELED,
                SubscriptionStatus.EXPIRED,
            ):
                # Do not revive terminal subscriptions.
                return sub["org_id"]
            # Guard against stale past_due older than current active cycle start.
            if (
                event.provider_event_created_at is not None
                and event.provider_event_created_at < sub["current_period_start"]
            ):
                return sub["org_id"]

            await repo.transition_subscription_status(
                conn,
                subscription_id=sub["id"],
                status=SubscriptionStatus.PAST_DUE.value,
            )
            return sub["org_id"]

        if etype in (
            BillingEventType.SUBSCRIPTION_HALTED,
            BillingEventType.SUBSCRIPTION_CANCELED,
        ):
            if current_status is SubscriptionStatus.CANCELED:
                return sub["org_id"]
            await repo.transition_subscription_status(
                conn,
                subscription_id=sub["id"],
                status=SubscriptionStatus.CANCELED.value,
                clear_pending=True,
                canceled_at=now,
            )
            return sub["org_id"]

        raise BadRequestException(f"Unhandled billing event type: {etype.value}")

    # ------------------------------------------------------------------
    # 5. Webhook Ingestion, Deduplication, Out-of-Order & Retry Recovery
    # ------------------------------------------------------------------

    async def process_webhook(
        self,
        *,
        provider_name: str,
        raw_body: bytes,
        headers: Mapping[str, str],
        now: datetime | None = None,
    ) -> WebhookProcessResponse:
        current_time = _utc_now(now)
        provider = get_payment_provider(provider_name)

        if not provider.verify_webhook_signature(raw_body, headers):
            raise WebhookSignatureException()

        event = provider.parse_webhook_event(raw_body, headers)

        # Persist event first so failure state is durably recorded if business tx rolls back.
        db = get_pool()
        inserted = await repo.insert_webhook_event(
            db,
            provider=event.provider.value,
            provider_event_id=event.provider_event_id,
            event_type=event.event_type.value,
            payload=event.sanitized_payload,
            provider_event_created_at=event.provider_event_created_at,
        )

        if inserted is None:
            existing = await repo.get_webhook_event_by_provider_id(
                db,
                provider=event.provider.value,
                provider_event_id=event.provider_event_id,
            )
            if existing is None:
                raise RuntimeError("Webhook deduplication lookup failed")
            if existing["status"] == BillingWebhookStatus.PROCESSED.value:
                return WebhookProcessResponse(
                    event_id=existing["id"],
                    provider_event_id=event.provider_event_id,
                    status=existing["status"],
                    duplicate=True,
                )
            event_row_id = existing["id"]
        else:
            event_row_id = inserted["id"]

        return await self._execute_stored_webhook(
            event_row_id=event_row_id,
            normalized_event=event,
            now=current_time,
        )

    async def _execute_stored_webhook(
        self,
        *,
        event_row_id: UUID,
        normalized_event: NormalizedBillingEvent,
        now: datetime,
    ) -> WebhookProcessResponse:
        affected_org_id: UUID | None = None
        ignored_out_of_order = False

        try:
            async with transaction() as conn:
                locked = await repo.lock_webhook_event_by_id(conn, event_row_id)
                if locked is None:
                    raise NotFoundException("Webhook event not found")
                if locked["status"] == BillingWebhookStatus.PROCESSED.value:
                    return WebhookProcessResponse(
                        event_id=locked["id"],
                        provider_event_id=locked["provider_event_id"],
                        status=BillingWebhookStatus.PROCESSED.value,
                        duplicate=True,
                    )

                await repo.mark_webhook_processing(conn, event_row_id)

                # Out-of-order check using provider event timestamp + subscription ref.
                if (
                    normalized_event.provider_subscription_id is not None
                    and normalized_event.provider_event_created_at is not None
                ):
                    newer_exists = await repo.has_newer_processed_event(
                        conn,
                        provider=normalized_event.provider.value,
                        provider_subscription_id=normalized_event.provider_subscription_id,
                        event_created_at=normalized_event.provider_event_created_at,
                        exclude_event_id=event_row_id,
                    )
                    if newer_exists:
                        ignored_out_of_order = True

                if not ignored_out_of_order:
                    affected_org_id = await self._apply_normalized_event_in_tx(
                        conn,
                        event=normalized_event,
                        now=now,
                    )

                await repo.mark_webhook_processed(
                    conn,
                    event_id=event_row_id,
                    processed_at=now,
                )
        except Exception as exc:
            safe_reason = (
                f"{exc.code}: {exc.message}"
                if isinstance(exc, AppException)
                else type(exc).__name__
            )
            await repo.mark_webhook_failed(
                get_pool(),
                event_id=event_row_id,
                failure_reason=safe_reason,
            )
            logger.warning(
                "billing_webhook_processing_failed",
                extra={
                    "event_id": str(event_row_id),
                    "provider": normalized_event.provider.value,
                    "event_type": normalized_event.event_type.value,
                    "reason": safe_reason,
                },
            )
            raise

        if affected_org_id is not None:
            await entitlement_cache.invalidate_org_entitlements(affected_org_id)

        return WebhookProcessResponse(
            event_id=event_row_id,
            provider_event_id=normalized_event.provider_event_id,
            status=BillingWebhookStatus.PROCESSED.value,
            duplicate=False,
            ignored_out_of_order=ignored_out_of_order,
        )

    async def retry_failed_webhooks(
        self,
        *,
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, int]:
        current_time = _utc_now(now)
        summary = {"checked": 0, "processed": 0, "failed": 0, "skipped": 0}

        event_ids = await repo.list_retryable_failed_webhook_ids(
            get_pool(),
            max_retries=settings.billing_webhook_max_retries,
            limit=limit,
        )

        for event_id in event_ids:
            summary["checked"] += 1
            try:
                async with transaction() as conn:
                    locked = await repo.lock_webhook_event_by_id(
                        conn,
                        event_id,
                        skip_locked=True,
                    )
                    if (
                        locked is None
                        or locked["status"] == BillingWebhookStatus.PROCESSED.value
                        or int(locked["attempt_count"])
                        >= settings.billing_webhook_max_retries
                    ):
                        summary["skipped"] += 1
                        continue

                    provider = get_payment_provider(locked["provider"])
                    normalized = provider.parse_webhook_event(
                        locked["payload"].encode("utf-8"),
                        {},
                    )

                    await repo.mark_webhook_processing(conn, event_id)

                    ignored_out_of_order = False
                    if (
                        normalized.provider_subscription_id is not None
                        and normalized.provider_event_created_at is not None
                    ):
                        ignored_out_of_order = await repo.has_newer_processed_event(
                            conn,
                            provider=normalized.provider.value,
                            provider_subscription_id=normalized.provider_subscription_id,
                            event_created_at=normalized.provider_event_created_at,
                            exclude_event_id=event_id,
                        )

                    affected_org_id = None
                    if not ignored_out_of_order:
                        affected_org_id = await self._apply_normalized_event_in_tx(
                            conn,
                            event=normalized,
                            now=current_time,
                        )

                    await repo.mark_webhook_processed(
                        conn,
                        event_id=event_id,
                        processed_at=current_time,
                    )

                if affected_org_id is not None:
                    await entitlement_cache.invalidate_org_entitlements(affected_org_id)
                summary["processed"] += 1
            except Exception as exc:
                safe_reason = (
                    f"{exc.code}: {exc.message}"
                    if isinstance(exc, AppException)
                    else type(exc).__name__
                )
                await repo.mark_webhook_failed(
                    get_pool(),
                    event_id=event_id,
                    failure_reason=safe_reason,
                )
                summary["failed"] += 1

        return summary

    # ------------------------------------------------------------------
    # 6. Superadmin Manual Billing Assignment
    # ------------------------------------------------------------------

    async def admin_assign(
        self,
        *,
        actor_user_id: UUID,
        payload: AdminBillingAssignRequest,
        now: datetime | None = None,
    ) -> AdminBillingAssignResponse:
        current_time = _utc_now(now)
        subscription_id: UUID | None = None
        override_id: UUID | None = None
        revoked_count = 0

        async with transaction() as conn:
            if not await repo.organization_exists(conn, payload.org_id):
                raise NotFoundException("Target organization not found")

            if payload.action == "assign_plan":
                plan = None
                if payload.plan_id is not None:
                    plan = await repo.get_plan_by_id(conn, payload.plan_id)
                elif payload.plan_code is not None:
                    plan = await repo.get_plan_by_code(conn, payload.plan_code)
                if plan is None:
                    raise NotFoundException("Target plan not found")
                if not plan["is_active"]:
                    raise BadRequestException("Target plan is not active")

                currency = payload.currency.value
                amount = payload.amount
                plan_price_id = payload.plan_price_id
                interval = BillingInterval.CUSTOM

                if plan_price_id is not None:
                    price = await repo.get_plan_price_with_plan(conn, plan_price_id)
                    if price is None or price["plan_id"] != plan["id"]:
                        raise BadRequestException(
                            "plan_price_id does not belong to the specified plan"
                        )
                    currency = price["currency"]
                    amount = int(price["amount"])
                    interval = BillingInterval(price["billing_interval"])

                period_start = payload.period_start or current_time
                period_end = payload.period_end or advance_billing_period(
                    period_start, interval
                )
                if period_end <= period_start:
                    raise BadRequestException("period_end must be after period_start")

                # Close out any existing current subscription cleanly (preserve history).
                existing = await repo.lock_current_subscription(conn, payload.org_id)
                if existing is not None:
                    await repo.transition_subscription_status(
                        conn,
                        subscription_id=existing["id"],
                        status=SubscriptionStatus.CANCELED.value,
                        clear_pending=True,
                        canceled_at=current_time,
                    )

                created = await repo.insert_subscription(
                    conn,
                    org_id=payload.org_id,
                    plan_id=plan["id"],
                    plan_price_id=plan_price_id,
                    status=payload.status.value,
                    provider=PaymentProviderType.MANUAL.value,
                    provider_subscription_id=None,
                    currency=currency,
                    amount=amount,
                    current_period_start=period_start,
                    current_period_end=period_end,
                )
                subscription_id = created["id"]

            elif payload.action == "extend_period":
                sub = await repo.lock_current_subscription(conn, payload.org_id)
                if sub is None:
                    raise NotFoundException(
                        "No current subscription found to extend for organization"
                    )
                if payload.period_end is not None:
                    new_end = payload.period_end
                else:
                    assert payload.extend_days is not None
                    base = max(sub["current_period_end"], current_time)
                    new_end = base + timedelta(days=payload.extend_days)

                if new_end <= sub["current_period_start"]:
                    raise BadRequestException(
                        "New period_end must be after current_period_start"
                    )

                next_status = (
                    SubscriptionStatus.ACTIVE.value
                    if sub["status"] == SubscriptionStatus.PAST_DUE.value
                    else sub["status"]
                )
                updated = await repo.transition_subscription_status(
                    conn,
                    subscription_id=sub["id"],
                    status=next_status,
                    current_period_end=new_end,
                )
                subscription_id = updated["id"]

            elif payload.action == "create_override":
                assert payload.override is not None
                feat = await repo.get_feature(conn, payload.override.feature_code)
                if feat is None:
                    raise NotFoundException(
                        f"Feature '{payload.override.feature_code}' not found"
                    )
                created_ov = await repo.insert_entitlement_override(
                    conn,
                    org_id=payload.org_id,
                    feature_code=payload.override.feature_code,
                    override_type=payload.override.override_type.value,
                    value=payload.override.value,
                    priority=payload.override.priority,
                    reason=payload.override.reason,
                    source_type=OverrideSourceType.ADMIN.value,
                    source_reference_id=str(actor_user_id),
                    expires_at=payload.override.expires_at,
                )
                assert created_ov is not None
                override_id = created_ov["id"]

            elif payload.action == "revoke_overrides":
                revoked_count = await repo.revoke_org_overrides(
                    conn,
                    org_id=payload.org_id,
                    now=current_time,
                    feature_code=payload.feature_code,
                    override_id=payload.override_id,
                )

            elif payload.action == "cancel_immediately":
                sub = await repo.lock_current_subscription(conn, payload.org_id)
                if sub is None:
                    raise NotFoundException(
                        "No current subscription found to cancel for organization"
                    )
                updated = await repo.transition_subscription_status(
                    conn,
                    subscription_id=sub["id"],
                    status=SubscriptionStatus.CANCELED.value,
                    clear_pending=True,
                    canceled_at=current_time,
                )
                subscription_id = updated["id"]

        await entitlement_cache.invalidate_org_entitlements(payload.org_id)

        audit_logger.info(
            "billing_admin_assignment",
            extra={
                "actor_user_id": str(actor_user_id),
                "target_org_id": str(payload.org_id),
                "action": payload.action,
                "subscription_id": str(subscription_id) if subscription_id else None,
                "override_id": str(override_id) if override_id else None,
                "revoked_count": revoked_count,
                "reason": payload.reason,
            },
        )

        return AdminBillingAssignResponse(
            org_id=payload.org_id,
            action=payload.action,
            subscription_id=subscription_id,
            override_id=override_id,
            revoked_count=revoked_count,
            status="completed",
        )

    # ------------------------------------------------------------------
    # 7. Scheduled Jobs (Expiration & Pending Plan Changes)
    # ------------------------------------------------------------------

    async def process_expirations(
        self,
        *,
        limit: int = 200,
        now: datetime | None = None,
    ) -> dict[str, int]:
        current_time = _utc_now(now)
        counts = {"checked": 0, "canceled": 0, "expired": 0, "skipped": 0}

        sub_ids = await repo.list_expired_subscription_ids(
            get_pool(),
            now=current_time,
            grace_period_days=settings.billing_grace_period_days,
            limit=limit,
        )

        for sub_id in sub_ids:
            counts["checked"] += 1
            affected_org_id: UUID | None = None

            async with transaction() as conn:
                sub = await repo.lock_subscription_by_id(conn, sub_id)
                if sub is None:
                    counts["skipped"] += 1
                    continue

                is_eligible, _, _ = evaluate_subscription_eligibility(
                    sub, now=current_time
                )
                if is_eligible:
                    counts["skipped"] += 1
                    continue

                status = SubscriptionStatus(sub["status"])
                if status in (
                    SubscriptionStatus.CANCELED,
                    SubscriptionStatus.EXPIRED,
                ):
                    counts["skipped"] += 1
                    continue

                if status is SubscriptionStatus.ACTIVE and sub["cancel_at_period_end"]:
                    target = SubscriptionStatus.CANCELED.value
                    counts["canceled"] += 1
                else:
                    target = SubscriptionStatus.EXPIRED.value
                    counts["expired"] += 1

                await repo.transition_subscription_status(
                    conn,
                    subscription_id=sub["id"],
                    status=target,
                    clear_pending=True,
                )
                affected_org_id = sub["org_id"]

            if affected_org_id is not None:
                await entitlement_cache.invalidate_org_entitlements(affected_org_id)

        return counts

    async def apply_pending_plan_changes(
        self,
        *,
        limit: int = 200,
        now: datetime | None = None,
    ) -> dict[str, int]:
        current_time = _utc_now(now)
        counts = {"checked": 0, "applied": 0, "canceled": 0, "skipped": 0}

        sub_ids = await repo.list_due_pending_plan_change_ids(
            get_pool(),
            now=current_time,
            limit=limit,
        )

        for sub_id in sub_ids:
            counts["checked"] += 1
            affected_org_id: UUID | None = None

            async with transaction() as conn:
                sub = await repo.lock_subscription_by_id(conn, sub_id)
                if (
                    sub is None
                    or sub["pending_plan_id"] is None
                    or sub["pending_plan_price_id"] is None
                    or sub["current_period_end"] > current_time
                ):
                    counts["skipped"] += 1
                    continue

                # Cancellation always takes precedence over scheduled downgrade.
                if sub["cancel_at_period_end"]:
                    await repo.transition_subscription_status(
                        conn,
                        subscription_id=sub["id"],
                        status=SubscriptionStatus.CANCELED.value,
                        clear_pending=True,
                    )
                    affected_org_id = sub["org_id"]
                    counts["canceled"] += 1
                else:
                    pending_price = await repo.get_plan_price_with_plan(
                        conn, sub["pending_plan_price_id"]
                    )
                    if pending_price is None or not pending_price["plan_is_active"]:
                        counts["skipped"] += 1
                        continue

                    new_start = sub["current_period_end"]
                    new_end = advance_billing_period(
                        new_start,
                        BillingInterval(pending_price["billing_interval"]),
                    )
                    await repo.renew_and_apply_plan(
                        conn,
                        subscription_id=sub["id"],
                        plan_id=pending_price["plan_id"],
                        plan_price_id=pending_price["id"],
                        currency=pending_price["currency"],
                        amount=int(pending_price["amount"]),
                        new_period_start=new_start,
                        new_period_end=new_end,
                    )
                    affected_org_id = sub["org_id"]
                    counts["applied"] += 1

            if affected_org_id is not None:
                await entitlement_cache.invalidate_org_entitlements(affected_org_id)

        return counts


billing_service = BillingService()
