"""
FastAPI entitlement dependencies.

IMPORTANT:
- `require_quota` is a fast-fail HTTP gate; it is NOT a substitute for atomic
  usage reservations (`reserve_usage`) or transactional static-limit locks
  (`enforce_static_limit_in_tx`) during write operations.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from app.core.exceptions import (
    FeatureNotAllowedException,
    QuotaExceededException,
    SubscriptionRequiredException,
)
from app.modules.auth.dependencies import get_current_org_user
from app.modules.entitlements.service import entitlement_service
from app.modules.users.schemas import CurrentUser


async def require_active_subscription(
    user: Annotated[CurrentUser, Depends(get_current_org_user)],
) -> CurrentUser:
    """Ensure the authenticated user's organization has an eligible subscription."""
    assert user.org_id is not None
    if not await entitlement_service.has_eligible_subscription(user.org_id):
        raise SubscriptionRequiredException()
    return user


def require_feature(feature_code: str):
    """Dependency factory ensuring the organization has `feature_code` enabled."""

    async def dependency(
        user: Annotated[CurrentUser, Depends(require_active_subscription)],
    ) -> CurrentUser:
        assert user.org_id is not None
        entitlement = await entitlement_service.get_entitlement(
            user.org_id,
            feature_code,
        )
        if not entitlement.is_allowed:
            raise FeatureNotAllowedException(
                f"Feature '{feature_code}' is not enabled on your current plan",
                details={"feature_code": feature_code},
            )
        return user

    return dependency


def require_quota(feature_code: str, amount: int = 1):
    """
    Dependency factory ensuring the organization appears to have at least
    `amount` remaining quota for `feature_code`.

    Write paths must still enforce quota atomically inside PostgreSQL transactions.
    """

    async def dependency(
        user: Annotated[CurrentUser, Depends(require_active_subscription)],
    ) -> CurrentUser:
        assert user.org_id is not None
        entitlement = await entitlement_service.get_entitlement(
            user.org_id,
            feature_code,
        )
        if not entitlement.is_allowed:
            raise FeatureNotAllowedException(
                f"Feature '{feature_code}' is not enabled on your current plan",
                details={"feature_code": feature_code},
            )
        if not entitlement.is_unlimited and (
            entitlement.remaining_amount is None
            or entitlement.remaining_amount < amount
        ):
            raise QuotaExceededException(
                f"Quota exceeded for '{feature_code}'",
                details={
                    "feature_code": feature_code,
                    "limit": entitlement.limit,
                    "used": entitlement.used_amount,
                    "reserved": entitlement.reserved_amount,
                    "requested": amount,
                },
            )
        return user

    return dependency


ActiveSubscriptionUserDep = Annotated[
    CurrentUser,
    Depends(require_active_subscription),
]
