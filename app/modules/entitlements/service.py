"""
Entitlement Engine Service.

Centralizes:
- Subscription eligibility and grace-period checks.
- Base plan entitlement + deterministic set/add override resolution.
- Redis cache reads/writes with safe PostgreSQL fallback.
- Atomic PostgreSQL usage reservations, commits, releases, and direct recording.
- Transactional static limit enforcement (e.g., ig.accounts, ig.automations_active).
- Billing summary aggregation and periodic usage reconciliation.

No router, integration, or Celery worker should duplicate entitlement logic.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.core.config import settings
from app.core.database import DBExecutor, get_pool, transaction
from app.core.enum.billing import (
    BillingInterval,
    Currency,
    FeatureType,
    OverrideType,
    SubscriptionStatus,
    UsageEventStatus,
)
from app.core.exceptions import (
    BadRequestException,
    FeatureNotAllowedException,
    InvalidStateTransitionException,
    NotFoundException,
    QuotaExceededException,
    SubscriptionRequiredException,
)
from app.modules.entitlements import cache
from app.modules.entitlements import repository as repo
from app.modules.entitlements.schemas import (
    BillingSummaryEntitlementItem,
    BillingSummaryResponse,
    CachedFeatureLimit,
    CachedOrgEntitlements,
    PendingPlanSummary,
    ResolvedEntitlement,
    UsageReconciliationSummary,
    UsageReservationResult,
)

logger = logging.getLogger(__name__)


def _utc_now(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def evaluate_subscription_eligibility(
    subscription: Mapping[str, Any] | None,
    *,
    now: datetime,
    grace_period_days: int | None = None,
) -> tuple[bool, bool, datetime | None]:
    """
    Centralized subscription eligibility & past_due grace evaluation.

    Returns:
        (is_eligible, is_in_grace_period, eligible_until)
    """
    if subscription is None:
        return False, False, None

    status = subscription["status"]
    period_end: datetime = subscription["current_period_end"]
    grace_days = (
        settings.billing_grace_period_days
        if grace_period_days is None
        else grace_period_days
    )

    if status in (SubscriptionStatus.TRIALING.value, SubscriptionStatus.ACTIVE.value):
        if now < period_end:
            return True, False, period_end
        return False, False, None

    if status == SubscriptionStatus.PAST_DUE.value:
        grace_end = period_end + timedelta(days=grace_days)
        if now < grace_end:
            return True, True, grace_end
        return False, False, None

    # canceled / expired / unknown -> deny paid entitlements
    return False, False, None


def compute_effective_limit(
    *,
    base_exists: bool,
    base_limit: int | None,
    active_overrides: list[Mapping[str, Any]],
) -> tuple[bool, int | None, bool]:
    """
    Apply deterministic set & add override rules to a base plan entitlement.

    Returns:
        (is_allowed, effective_limit, is_unlimited)
    """
    if not base_exists:
        is_unlimited = False
        effective_limit: int | None = 0
    elif base_limit is None:
        is_unlimited = True
        effective_limit = None
    else:
        is_unlimited = False
        effective_limit = int(base_limit)

    # Step 3: Highest precedence active SET override wins.
    # active_overrides is already sorted by (priority DESC, created_at DESC, id DESC).
    set_overrides = [
        o for o in active_overrides if o["override_type"] == OverrideType.SET.value
    ]
    if set_overrides:
        winner = set_overrides[0]
        winner_val = winner["value"]
        if winner_val is None:
            is_unlimited = True
            effective_limit = None
        else:
            is_unlimited = False
            effective_limit = int(winner_val)

    # Step 4: Sum all active ADD overrides; apply only to finite limits.
    add_total = sum(
        int(o["value"])
        for o in active_overrides
        if o["override_type"] == OverrideType.ADD.value and o["value"] is not None
    )
    if not is_unlimited:
        assert effective_limit is not None
        effective_limit = effective_limit + add_total

    is_allowed = is_unlimited or (effective_limit is not None and effective_limit >= 1)
    return is_allowed, (None if is_unlimited else effective_limit), is_unlimited


def _to_reservation_result(
    row: Mapping[str, Any],
    *,
    reused: bool = False,
) -> UsageReservationResult:
    return UsageReservationResult(
        reservation_id=row["reservation_id"] or row["id"],
        org_id=row["org_id"],
        feature_code=row["feature_code"],
        amount=int(row["amount"]),
        status=UsageEventStatus(row["status"]),
        period_start=row["period_start"],
        period_end=row["period_end"],
        idempotency_key=row["idempotency_key"],
        external_reference_id=row["external_reference_id"],
        reused=reused,
    )


def _compute_remaining(
    *,
    feature_type: FeatureType,
    is_allowed: bool,
    is_unlimited: bool,
    limit: int | None,
    used_amount: int,
    reserved_amount: int,
) -> int | None:
    if feature_type is FeatureType.BOOLEAN:
        return None
    if is_unlimited:
        return None
    if not is_allowed or limit is None:
        return 0
    return max(0, limit - used_amount - reserved_amount)


class EntitlementService:
    """Authoritative entitlement resolution and usage enforcement service."""

    # ------------------------------------------------------------------
    # Resolution (PostgreSQL authoritative + optional Redis read-through)
    # ------------------------------------------------------------------

    async def resolve_entitlement(
        self,
        org_id: UUID,
        feature_code: str,
        *,
        db: DBExecutor | None = None,
        now: datetime | None = None,
    ) -> ResolvedEntitlement:
        """
        Resolve a single feature entitlement directly from PostgreSQL.
        Always authoritative; never depends on Redis.
        """
        executor = db or get_pool()
        current_time = _utc_now(now)

        feature = await repo.get_feature(executor, feature_code)
        if feature is None:
            return ResolvedEntitlement(
                feature_code=feature_code,
                feature_type=FeatureType.BOOLEAN,
                is_allowed=False,
                limit=0,
                is_unlimited=False,
                subscription_status=None,
                period_start=None,
                period_end=None,
                used_amount=0,
                reserved_amount=0,
                remaining_amount=0,
            )

        feature_type = FeatureType(feature["feature_type"])
        subscription = await repo.get_current_subscription(executor, org_id)
        is_eligible, _, _ = evaluate_subscription_eligibility(
            subscription, now=current_time
        )

        if not is_eligible or subscription is None:
            sub_status = (
                SubscriptionStatus(subscription["status"])
                if subscription is not None
                else None
            )
            return ResolvedEntitlement(
                feature_code=feature_code,
                feature_type=feature_type,
                is_allowed=False,
                limit=0,
                is_unlimited=False,
                subscription_status=sub_status,
                period_start=subscription["current_period_start"]
                if subscription is not None
                else None,
                period_end=subscription["current_period_end"]
                if subscription is not None
                else None,
                used_amount=0,
                reserved_amount=0,
                remaining_amount=None if feature_type is FeatureType.BOOLEAN else 0,
            )

        base_exists, base_limit = await repo.get_plan_entitlement_for_feature(
            executor,
            subscription["plan_id"],
            feature_code,
        )
        overrides = await repo.list_active_overrides(
            executor,
            org_id=org_id,
            now=current_time,
            feature_code=feature_code,
        )
        is_allowed, effective_limit, is_unlimited = compute_effective_limit(
            base_exists=base_exists,
            base_limit=base_limit,
            active_overrides=overrides,
        )

        used_amount = 0
        reserved_amount = 0
        if feature_type is FeatureType.METERED:
            period_row = await repo.get_usage_period(
                executor,
                org_id=org_id,
                feature_code=feature_code,
                period_start=subscription["current_period_start"],
            )
            if period_row is not None:
                used_amount = int(period_row["used_amount"])
                reserved_amount = int(period_row["reserved_amount"])

        remaining = _compute_remaining(
            feature_type=feature_type,
            is_allowed=is_allowed,
            is_unlimited=is_unlimited,
            limit=effective_limit,
            used_amount=used_amount,
            reserved_amount=reserved_amount,
        )

        return ResolvedEntitlement(
            feature_code=feature_code,
            feature_type=feature_type,
            is_allowed=is_allowed,
            limit=effective_limit,
            is_unlimited=is_unlimited,
            subscription_status=SubscriptionStatus(subscription["status"]),
            period_start=subscription["current_period_start"],
            period_end=subscription["current_period_end"],
            used_amount=used_amount,
            reserved_amount=reserved_amount,
            remaining_amount=remaining,
        )

    async def _build_and_cache_org_limits(
        self,
        org_id: UUID,
        *,
        db: DBExecutor,
        now: datetime,
    ) -> CachedOrgEntitlements:
        features = await repo.list_all_features(db)
        subscription = await repo.get_current_subscription(db, org_id)
        is_eligible, _, eligible_until = evaluate_subscription_eligibility(
            subscription, now=now
        )

        cached_features: dict[str, CachedFeatureLimit] = {}

        if not is_eligible or subscription is None:
            for feat in features:
                code = feat["code"]
                cached_features[code] = CachedFeatureLimit(
                    feature_code=code,
                    feature_type=FeatureType(feat["feature_type"]),
                    is_allowed=False,
                    limit=0,
                    is_unlimited=False,
                )
            payload = CachedOrgEntitlements(
                org_id=org_id,
                subscription_status=(
                    SubscriptionStatus(subscription["status"])
                    if subscription is not None
                    else None
                ),
                plan_code=subscription["plan_code"]
                if subscription is not None
                else None,
                period_start=subscription["current_period_start"]
                if subscription is not None
                else None,
                period_end=subscription["current_period_end"]
                if subscription is not None
                else None,
                eligible_until=None,
                features=cached_features,
            )
            await cache.set_cached_entitlements(org_id, payload, now=now)
            return payload

        base_map = await repo.get_plan_entitlements(db, subscription["plan_id"])
        all_overrides = await repo.list_active_overrides(db, org_id=org_id, now=now)
        overrides_by_feature: dict[str, list[asyncpg.Record]] = {}
        earliest_override_expiry: datetime | None = None

        for ov in all_overrides:
            overrides_by_feature.setdefault(ov["feature_code"], []).append(ov)
            exp = ov["expires_at"]
            if exp is not None and (
                earliest_override_expiry is None or exp < earliest_override_expiry
            ):
                earliest_override_expiry = exp

        cache_bound = eligible_until
        if earliest_override_expiry is not None and (
            cache_bound is None or earliest_override_expiry < cache_bound
        ):
            cache_bound = earliest_override_expiry

        for feat in features:
            code = feat["code"]
            base_exists = code in base_map
            is_allowed, effective_limit, is_unlimited = compute_effective_limit(
                base_exists=base_exists,
                base_limit=base_map.get(code),
                active_overrides=overrides_by_feature.get(code, []),
            )
            cached_features[code] = CachedFeatureLimit(
                feature_code=code,
                feature_type=FeatureType(feat["feature_type"]),
                is_allowed=is_allowed,
                limit=effective_limit,
                is_unlimited=is_unlimited,
            )

        payload = CachedOrgEntitlements(
            org_id=org_id,
            subscription_status=SubscriptionStatus(subscription["status"]),
            plan_code=subscription["plan_code"],
            period_start=subscription["current_period_start"],
            period_end=subscription["current_period_end"],
            eligible_until=cache_bound,
            features=cached_features,
        )
        await cache.set_cached_entitlements(org_id, payload, now=now)
        return payload

    async def get_entitlement_map(
        self,
        org_id: UUID,
        *,
        db: DBExecutor | None = None,
        now: datetime | None = None,
        bypass_cache: bool = False,
    ) -> dict[str, ResolvedEntitlement]:
        """Return resolved entitlements for all platform features."""
        executor = db or get_pool()
        current_time = _utc_now(now)

        cached: CachedOrgEntitlements | None = None
        if not bypass_cache:
            cached = await cache.get_cached_entitlements(org_id, now=current_time)

        if cached is None:
            cached = await self._build_and_cache_org_limits(
                org_id, db=executor, now=current_time
            )

        usage_map: dict[str, asyncpg.Record] = {}
        if cached.period_start is not None:
            usage_map = await repo.list_usage_periods_for_org(
                executor,
                org_id=org_id,
                period_start=cached.period_start,
            )

        resolved: dict[str, ResolvedEntitlement] = {}
        for code, item in cached.features.items():
            used = 0
            reserved = 0
            if item.feature_type is FeatureType.METERED and code in usage_map:
                used = int(usage_map[code]["used_amount"])
                reserved = int(usage_map[code]["reserved_amount"])

            remaining = _compute_remaining(
                feature_type=item.feature_type,
                is_allowed=item.is_allowed,
                is_unlimited=item.is_unlimited,
                limit=item.limit,
                used_amount=used,
                reserved_amount=reserved,
            )
            resolved[code] = ResolvedEntitlement(
                feature_code=code,
                feature_type=item.feature_type,
                is_allowed=item.is_allowed,
                limit=item.limit,
                is_unlimited=item.is_unlimited,
                subscription_status=cached.subscription_status,
                period_start=cached.period_start,
                period_end=cached.period_end,
                used_amount=used,
                reserved_amount=reserved,
                remaining_amount=remaining,
            )

        return resolved

    async def get_entitlement(
        self,
        org_id: UUID,
        feature_code: str,
        *,
        db: DBExecutor | None = None,
        now: datetime | None = None,
        bypass_cache: bool = False,
    ) -> ResolvedEntitlement:
        """Read-through cached entitlement lookup with safe PostgreSQL fallback."""
        entitlement_map = await self.get_entitlement_map(
            org_id,
            db=db,
            now=now,
            bypass_cache=bypass_cache,
        )
        if feature_code in entitlement_map:
            return entitlement_map[feature_code]
        # Unknown feature fails closed.
        return ResolvedEntitlement(
            feature_code=feature_code,
            feature_type=FeatureType.BOOLEAN,
            is_allowed=False,
            limit=0,
            is_unlimited=False,
            used_amount=0,
            reserved_amount=0,
            remaining_amount=0,
        )

    async def can_consume(
        self,
        org_id: UUID,
        feature_code: str,
        amount: int = 1,
        *,
        db: DBExecutor | None = None,
        now: datetime | None = None,
    ) -> bool:
        if amount < 1:
            raise BadRequestException("Requested consumption amount must be >= 1")

        entitlement = await self.get_entitlement(
            org_id,
            feature_code,
            db=db,
            now=now,
        )
        if not entitlement.is_allowed:
            return False
        if entitlement.is_unlimited:
            return True
        if entitlement.feature_type is FeatureType.BOOLEAN:
            return entitlement.is_allowed
        if entitlement.feature_type is FeatureType.METERED:
            return (entitlement.remaining_amount or 0) >= amount
        return (entitlement.limit or 0) >= amount

    async def has_eligible_subscription(
        self,
        org_id: UUID,
        *,
        db: DBExecutor | None = None,
        now: datetime | None = None,
    ) -> bool:
        executor = db or get_pool()
        current_time = _utc_now(now)
        sub = await repo.get_current_subscription(executor, org_id)
        is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
        return is_eligible

    # ------------------------------------------------------------------
    # Atomic Metered Usage Reservations, Commits, Releases & Recording
    # ------------------------------------------------------------------

    async def reserve_usage(
        self,
        org_id: UUID,
        feature_code: str,
        amount: int,
        idempotency_key: str,
        *,
        external_reference_id: str | None = None,
        now: datetime | None = None,
    ) -> UsageReservationResult:
        """
        Atomically verify quota and reserve metered usage in PostgreSQL.

        Idempotent: retries with the same (org_id, idempotency_key) return the
        original reservation without double-counting or shifting billing periods.
        """
        if amount < 1:
            raise BadRequestException("Reservation amount must be >= 1")
        if not idempotency_key or not idempotency_key.strip():
            raise BadRequestException("idempotency_key is required")

        current_time = _utc_now(now)

        async with transaction() as conn:
            # 1. Idempotency check BEFORE evaluating current period so retries
            # across billing-period boundaries return the original reservation.
            existing = await repo.get_usage_event_by_idempotency_key(
                conn,
                org_id=org_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return _to_reservation_result(existing, reused=True)

            # 2. Authoritative PostgreSQL subscription & entitlement resolution (never trust Redis).
            sub = await repo.get_current_subscription(conn, org_id)
            is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
            if not is_eligible or sub is None:
                raise SubscriptionRequiredException()

            entitlement = await self.resolve_entitlement(
                org_id,
                feature_code,
                db=conn,
                now=current_time,
            )
            if entitlement.period_start is None or entitlement.period_end is None:
                raise SubscriptionRequiredException()
            if entitlement.feature_type is not FeatureType.METERED:
                raise BadRequestException(
                    f"Feature '{feature_code}' is not a metered feature"
                )
            if not entitlement.is_allowed:
                raise FeatureNotAllowedException(
                    f"Feature '{feature_code}' is not enabled for your organization"
                )

            # 3. Ensure and row-lock usage_periods to serialize concurrent workers.
            period = await repo.ensure_and_lock_usage_period(
                conn,
                org_id=org_id,
                feature_code=feature_code,
                period_start=entitlement.period_start,
                period_end=entitlement.period_end,
            )

            # 4. Re-check idempotency after acquiring row lock (concurrent duplicate).
            existing = await repo.get_usage_event_by_idempotency_key(
                conn,
                org_id=org_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return _to_reservation_result(existing, reused=True)

            used_amount = int(period["used_amount"])
            reserved_amount = int(period["reserved_amount"])

            if not entitlement.is_unlimited:
                effective_limit = entitlement.limit or 0
                if used_amount + reserved_amount + amount > effective_limit:
                    raise QuotaExceededException(
                        f"Quota exceeded for '{feature_code}'",
                        details={
                            "feature_code": feature_code,
                            "limit": effective_limit,
                            "used": used_amount,
                            "reserved": reserved_amount,
                            "requested": amount,
                        },
                    )

            event_id = uuid4()
            inserted = await repo.insert_usage_event(
                conn,
                event_id=event_id,
                org_id=org_id,
                feature_code=feature_code,
                amount=amount,
                idempotency_key=idempotency_key,
                period_start=entitlement.period_start,
                period_end=entitlement.period_end,
                reservation_id=event_id,
                status=UsageEventStatus.RESERVED.value,
                external_reference_id=external_reference_id,
            )
            if inserted is None:
                # Concurrent insert won the unique constraint race.
                existing = await repo.get_usage_event_by_idempotency_key(
                    conn,
                    org_id=org_id,
                    idempotency_key=idempotency_key,
                )
                if existing is None:
                    raise RuntimeError("Usage reservation race recovery failed")
                return _to_reservation_result(existing, reused=True)

            await repo.add_usage_period_reserved(
                conn,
                org_id=org_id,
                feature_code=feature_code,
                period_start=entitlement.period_start,
                amount=amount,
            )

        return _to_reservation_result(inserted, reused=False)

    async def commit_usage(
        self,
        reservation_id: UUID,
        idempotency_key: str,
        *,
        org_id: UUID | None = None,
        external_reference_id: str | None = None,
    ) -> UsageReservationResult:
        """
        Atomically convert a reservation into confirmed consumed usage.
        Idempotent if already committed; rejects committing a released reservation.
        """
        if not idempotency_key or not idempotency_key.strip():
            raise BadRequestException("idempotency_key is required")

        async with transaction() as conn:
            routing = await repo.get_usage_event_routing(
                conn,
                reservation_id=reservation_id,
            )
            if routing is None:
                raise NotFoundException("Usage reservation not found")
            if org_id is not None and routing["org_id"] != org_id:
                raise NotFoundException("Usage reservation not found")

            # Strict global lock order: usage_periods -> usage_events.
            period = await repo.lock_usage_period(
                conn,
                org_id=routing["org_id"],
                feature_code=routing["feature_code"],
                period_start=routing["period_start"],
            )
            event = await repo.lock_usage_event_by_id(
                conn,
                reservation_id=reservation_id,
            )
            if event is None or period is None:
                raise NotFoundException("Usage reservation not found")

            current_status = UsageEventStatus(event["status"])
            if current_status is UsageEventStatus.COMMITTED:
                return _to_reservation_result(event, reused=True)
            if current_status is UsageEventStatus.RELEASED:
                raise InvalidStateTransitionException(
                    "Cannot commit a usage reservation that has already been released"
                )

            updated = await repo.update_usage_event_status(
                conn,
                event_id=reservation_id,
                status=UsageEventStatus.COMMITTED.value,
                external_reference_id=external_reference_id,
            )
            await repo.commit_usage_period_reservation(
                conn,
                org_id=routing["org_id"],
                feature_code=routing["feature_code"],
                period_start=routing["period_start"],
                amount=int(event["amount"]),
            )

        return _to_reservation_result(updated, reused=False)

    async def release_usage(
        self,
        reservation_id: UUID,
        idempotency_key: str,
        *,
        org_id: UUID | None = None,
    ) -> UsageReservationResult:
        """
        Atomically release an outstanding reservation (e.g. definitive Meta failure).
        Idempotent if already released; rejects releasing a committed reservation.
        """
        if not idempotency_key or not idempotency_key.strip():
            raise BadRequestException("idempotency_key is required")

        async with transaction() as conn:
            routing = await repo.get_usage_event_routing(
                conn,
                reservation_id=reservation_id,
            )
            if routing is None:
                raise NotFoundException("Usage reservation not found")
            if org_id is not None and routing["org_id"] != org_id:
                raise NotFoundException("Usage reservation not found")

            # Strict global lock order: usage_periods -> usage_events.
            period = await repo.lock_usage_period(
                conn,
                org_id=routing["org_id"],
                feature_code=routing["feature_code"],
                period_start=routing["period_start"],
            )
            event = await repo.lock_usage_event_by_id(
                conn,
                reservation_id=reservation_id,
            )
            if event is None or period is None:
                raise NotFoundException("Usage reservation not found")

            current_status = UsageEventStatus(event["status"])
            if current_status is UsageEventStatus.RELEASED:
                return _to_reservation_result(event, reused=True)
            if current_status is UsageEventStatus.COMMITTED:
                raise InvalidStateTransitionException(
                    "Cannot release a usage reservation that has already been committed"
                )

            updated = await repo.update_usage_event_status(
                conn,
                event_id=reservation_id,
                status=UsageEventStatus.RELEASED.value,
            )
            await repo.release_usage_period_reservation(
                conn,
                org_id=routing["org_id"],
                feature_code=routing["feature_code"],
                period_start=routing["period_start"],
                amount=int(event["amount"]),
            )

        return _to_reservation_result(updated, reused=False)

    async def record_usage(
        self,
        org_id: UUID,
        feature_code: str,
        amount: int,
        idempotency_key: str,
        *,
        external_reference_id: str | None = None,
        now: datetime | None = None,
    ) -> UsageReservationResult:
        """
        Atomically validate quota and record already-confirmed metered usage.
        For external side effects (like sending DMs), prefer reserve -> commit/release.
        """
        if amount < 1:
            raise BadRequestException("Usage amount must be >= 1")
        if not idempotency_key or not idempotency_key.strip():
            raise BadRequestException("idempotency_key is required")

        current_time = _utc_now(now)

        async with transaction() as conn:
            existing = await repo.get_usage_event_by_idempotency_key(
                conn,
                org_id=org_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return _to_reservation_result(existing, reused=True)

            sub = await repo.get_current_subscription(conn, org_id)
            is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
            if not is_eligible or sub is None:
                raise SubscriptionRequiredException()

            entitlement = await self.resolve_entitlement(
                org_id,
                feature_code,
                db=conn,
                now=current_time,
            )
            if entitlement.period_start is None or entitlement.period_end is None:
                raise SubscriptionRequiredException()
            if entitlement.feature_type is not FeatureType.METERED:
                raise BadRequestException(
                    f"Feature '{feature_code}' is not a metered feature"
                )
            if not entitlement.is_allowed:
                raise FeatureNotAllowedException(
                    f"Feature '{feature_code}' is not enabled for your organization"
                )

            period = await repo.ensure_and_lock_usage_period(
                conn,
                org_id=org_id,
                feature_code=feature_code,
                period_start=entitlement.period_start,
                period_end=entitlement.period_end,
            )

            existing = await repo.get_usage_event_by_idempotency_key(
                conn,
                org_id=org_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                return _to_reservation_result(existing, reused=True)

            used_amount = int(period["used_amount"])
            reserved_amount = int(period["reserved_amount"])

            if not entitlement.is_unlimited:
                effective_limit = entitlement.limit or 0
                if used_amount + reserved_amount + amount > effective_limit:
                    raise QuotaExceededException(
                        f"Quota exceeded for '{feature_code}'",
                        details={
                            "feature_code": feature_code,
                            "limit": effective_limit,
                            "used": used_amount,
                            "reserved": reserved_amount,
                            "requested": amount,
                        },
                    )

            event_id = uuid4()
            inserted = await repo.insert_usage_event(
                conn,
                event_id=event_id,
                org_id=org_id,
                feature_code=feature_code,
                amount=amount,
                idempotency_key=idempotency_key,
                period_start=entitlement.period_start,
                period_end=entitlement.period_end,
                reservation_id=None,
                status=UsageEventStatus.COMMITTED.value,
                external_reference_id=external_reference_id,
            )
            if inserted is None:
                existing = await repo.get_usage_event_by_idempotency_key(
                    conn,
                    org_id=org_id,
                    idempotency_key=idempotency_key,
                )
                if existing is None:
                    raise RuntimeError("Usage record race recovery failed")
                return _to_reservation_result(existing, reused=True)

            await repo.add_usage_period_used(
                conn,
                org_id=org_id,
                feature_code=feature_code,
                period_start=entitlement.period_start,
                amount=amount,
            )

        return _to_reservation_result(inserted, reused=False)

    # ------------------------------------------------------------------
    # Static Limit Enforcement (e.g., ig.accounts, ig.automations_active)
    # ------------------------------------------------------------------

    async def check_static_limit(
        self,
        org_id: UUID,
        feature_code: str,
        current_count: int,
        *,
        delta: int = 1,
        db: DBExecutor | None = None,
        now: datetime | None = None,
        raise_on_exceed: bool = False,
    ) -> bool:
        """
        Check whether adding `delta` to `current_count` fits the static limit.
        For write paths, always use `enforce_static_limit_in_tx` inside a DB transaction.
        """
        if current_count < 0 or delta < 0:
            raise BadRequestException("Resource counts must be non-negative")

        executor = db or get_pool()
        current_time = _utc_now(now)
        sub = await repo.get_current_subscription(executor, org_id)
        is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
        if not is_eligible or sub is None:
            if raise_on_exceed:
                raise SubscriptionRequiredException()
            return False

        entitlement = await self.resolve_entitlement(
            org_id,
            feature_code,
            db=executor,
            now=current_time,
        )

        if not entitlement.is_allowed:
            if raise_on_exceed:
                raise FeatureNotAllowedException(
                    f"Feature '{feature_code}' is not enabled for your organization"
                )
            return False

        if entitlement.is_unlimited:
            return True

        limit = entitlement.limit or 0
        if current_count + delta > limit:
            if raise_on_exceed:
                raise QuotaExceededException(
                    f"Static limit exceeded for '{feature_code}'",
                    details={
                        "feature_code": feature_code,
                        "limit": limit,
                        "current_count": current_count,
                        "requested": delta,
                    },
                )
            return False

        return True

    async def enforce_static_limit_in_tx(
        self,
        conn: asyncpg.Connection,
        *,
        org_id: UUID,
        feature_code: str,
        count_current: Callable[[asyncpg.Connection], Awaitable[int]],
        delta: int = 1,
        now: datetime | None = None,
    ) -> ResolvedEntitlement:
        """
        Atomically enforce a static resource limit inside an open transaction.

        1. Acquires a transaction-scoped PostgreSQL advisory lock for (org_id, feature_code).
        2. Resolves entitlement directly from PostgreSQL.
        3. Counts authoritative live rows inside the same transaction via `count_current(conn)`.
        4. Raises if adding `delta` exceeds the effective limit.
        """
        if delta < 0:
            raise BadRequestException("Requested resource delta must be non-negative")

        await repo.acquire_static_limit_lock(
            conn,
            org_id=org_id,
            feature_code=feature_code,
        )

        current_time = _utc_now(now)
        sub = await repo.get_current_subscription(conn, org_id)
        is_eligible, _, _ = evaluate_subscription_eligibility(sub, now=current_time)
        if not is_eligible or sub is None:
            raise SubscriptionRequiredException()

        entitlement = await self.resolve_entitlement(
            org_id,
            feature_code,
            db=conn,
            now=current_time,
        )
        if not entitlement.is_allowed:
            raise FeatureNotAllowedException(
                f"Feature '{feature_code}' is not enabled for your organization"
            )

        current_count = await count_current(conn)
        if not entitlement.is_unlimited:
            limit = entitlement.limit or 0
            if current_count + delta > limit:
                raise QuotaExceededException(
                    f"Limit exceeded for '{feature_code}' ({current_count}/{limit})",
                    details={
                        "feature_code": feature_code,
                        "limit": limit,
                        "current_count": current_count,
                        "requested": delta,
                    },
                )
            remaining: int | None = max(0, limit - current_count)
        else:
            remaining = None

        return entitlement.model_copy(
            update={
                "used_amount": current_count,
                "remaining_amount": remaining,
            }
        )

    # ------------------------------------------------------------------
    # Billing Summary
    # ------------------------------------------------------------------

    async def get_billing_summary(
        self,
        org_id: UUID,
        *,
        db: DBExecutor | None = None,
        now: datetime | None = None,
    ) -> BillingSummaryResponse:
        executor = db or get_pool()
        current_time = _utc_now(now)

        subscription = await repo.get_latest_subscription(executor, org_id)
        features = await repo.list_all_features(executor)
        entitlement_map = await self.get_entitlement_map(
            org_id,
            db=executor,
            now=current_time,
        )

        items: list[BillingSummaryEntitlementItem] = []
        for feat in features:
            code = feat["code"]
            resolved = entitlement_map.get(code)
            items.append(
                BillingSummaryEntitlementItem(
                    feature_code=code,
                    feature_name=feat["name"],
                    feature_type=FeatureType(feat["feature_type"]),
                    is_allowed=resolved.is_allowed if resolved else False,
                    limit=resolved.limit if resolved else 0,
                    is_unlimited=resolved.is_unlimited if resolved else False,
                    used_amount=resolved.used_amount if resolved else 0,
                    reserved_amount=resolved.reserved_amount if resolved else 0,
                    remaining_amount=resolved.remaining_amount if resolved else 0,
                )
            )

        if subscription is None:
            return BillingSummaryResponse(
                has_subscription=False,
                entitlements=items,
            )

        _, is_in_grace, _ = evaluate_subscription_eligibility(
            subscription, now=current_time
        )

        pending_downgrade: PendingPlanSummary | None = None
        if (
            subscription["pending_plan_id"] is not None
            and subscription["pending_plan_price_id"] is not None
        ):
            pending_downgrade = PendingPlanSummary(
                plan_id=subscription["pending_plan_id"],
                plan_code=subscription["pending_plan_code"],
                plan_name=subscription["pending_plan_name"],
                plan_price_id=subscription["pending_plan_price_id"],
                billing_interval=BillingInterval(
                    subscription["pending_billing_interval"]
                ),
                currency=Currency(subscription["pending_currency"]),
                amount=int(subscription["pending_amount"]),
            )

        billing_interval = (
            BillingInterval(subscription["billing_interval"])
            if subscription["billing_interval"] is not None
            else BillingInterval.CUSTOM
        )

        return BillingSummaryResponse(
            has_subscription=True,
            subscription_id=subscription["id"],
            plan_id=subscription["plan_id"],
            plan_code=subscription["plan_code"],
            plan_name=subscription["plan_name"],
            subscription_status=SubscriptionStatus(subscription["status"]),
            is_in_grace_period=is_in_grace,
            billing_interval=billing_interval,
            currency=Currency(subscription["currency"]),
            amount=int(subscription["amount"]),
            current_period_start=subscription["current_period_start"],
            current_period_end=subscription["current_period_end"],
            cancel_at_period_end=bool(subscription["cancel_at_period_end"]),
            canceled_at=subscription["canceled_at"],
            pending_downgrade=pending_downgrade,
            entitlements=items,
        )

    # ------------------------------------------------------------------
    # Scheduled Maintenance (Expired Top-ups & Usage Reconciliation)
    # ------------------------------------------------------------------

    async def process_expired_overrides(
        self,
        *,
        lookback_minutes: int = 120,
        now: datetime | None = None,
    ) -> int:
        """Invalidate Redis entitlement caches for orgs whose overrides recently expired."""
        current_time = _utc_now(now)
        org_ids = await repo.list_recently_expired_override_orgs(
            get_pool(),
            now=current_time,
            lookback=timedelta(minutes=lookback_minutes),
        )
        for org_id in org_ids:
            await cache.invalidate_org_entitlements(org_id)
        if org_ids:
            logger.info(
                "entitlement_expired_overrides_invalidated",
                extra={"orgs_invalidated": len(org_ids)},
            )
        return len(org_ids)

    async def reconcile_usage_periods(
        self,
        *,
        limit: int = 500,
        now: datetime | None = None,
    ) -> UsageReconciliationSummary:
        """
        Reconcile usage_periods against authoritative usage_events ledger,
        repair any aggregate drift, flag stale unresolved reservations,
        and invalidate affected Redis caches.
        """
        current_time = _utc_now(now)
        periods = await repo.list_usage_periods_for_reconciliation(
            get_pool(), limit=limit
        )

        repaired = 0
        affected_orgs: set[UUID] = set()

        for period in periods:
            async with transaction() as conn:
                locked = await repo.lock_usage_period(
                    conn,
                    org_id=period["org_id"],
                    feature_code=period["feature_code"],
                    period_start=period["period_start"],
                )
                if locked is None:
                    continue

                totals = await repo.sum_usage_events_for_period(
                    conn,
                    org_id=locked["org_id"],
                    feature_code=locked["feature_code"],
                    period_start=locked["period_start"],
                )
                expected_used = totals["committed_total"]
                expected_reserved = totals["reserved_total"]

                if (
                    int(locked["used_amount"]) != expected_used
                    or int(locked["reserved_amount"]) != expected_reserved
                ):
                    await repo.repair_usage_period_totals(
                        conn,
                        org_id=locked["org_id"],
                        feature_code=locked["feature_code"],
                        period_start=locked["period_start"],
                        used_amount=expected_used,
                        reserved_amount=expected_reserved,
                    )
                    repaired += 1
                    affected_orgs.add(locked["org_id"])
                    logger.warning(
                        "usage_period_reconciled",
                        extra={
                            "org_id": str(locked["org_id"]),
                            "feature_code": locked["feature_code"],
                            "previous_used": int(locked["used_amount"]),
                            "repaired_used": expected_used,
                            "previous_reserved": int(locked["reserved_amount"]),
                            "repaired_reserved": expected_reserved,
                        },
                    )

        stale_cutoff = current_time - timedelta(
            minutes=settings.billing_reservation_stale_minutes
        )
        stale_reservations = await repo.list_stale_reservations(
            get_pool(),
            cutoff=stale_cutoff,
            limit=limit,
        )
        for stale in stale_reservations:
            logger.warning(
                "usage_stale_reservation_detected",
                extra={
                    "reservation_id": str(stale["id"]),
                    "org_id": str(stale["org_id"]),
                    "feature_code": stale["feature_code"],
                    "amount": int(stale["amount"]),
                },
            )

        for org_id in affected_orgs:
            await cache.invalidate_org_entitlements(org_id)

        return UsageReconciliationSummary(
            periods_checked=len(periods),
            periods_repaired=repaired,
            stale_reservations_found=len(stale_reservations),
            orgs_invalidated=len(affected_orgs),
        )


entitlement_service = EntitlementService()
