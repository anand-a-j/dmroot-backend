"""
Public, tenant, and webhook billing API endpoints.

Prefix: /api/v1/billing
All routes stay thin: HTTP validation, authorization, and standard response formatting.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.core.enum.billing import Currency
from app.core.exceptions import BadRequestException
from app.core.responses import success_response
from app.modules.auth.dependencies import AdminUserDep, OrgUserDep
from app.modules.billing.schemas import CheckoutRequest, DowngradeRequest
from app.modules.billing.service import billing_service
from app.modules.entitlements.service import entitlement_service

router = APIRouter(prefix="/billing", tags=["billing"])

_MAX_BILLING_WEBHOOK_BODY_BYTES = 1_048_576  # 1 MiB


@router.get("/plans")
async def list_plans(
    currency: Currency | None = Query(default=None),
) -> dict:
    """List public active subscription plans with active prices and entitlements."""
    plans = await billing_service.list_public_plans(currency=currency)
    return success_response(
        data=[plan.model_dump(mode="json") for plan in plans],
        message="Plans retrieved successfully",
    )


@router.get("/summary")
async def get_billing_summary(
    current_user: OrgUserDep,
) -> dict:
    """Return current subscription, feature limits, usage, and remaining quota."""
    assert current_user.org_id is not None
    summary = await entitlement_service.get_billing_summary(current_user.org_id)
    return success_response(
        data=summary.model_dump(mode="json"),
        message="Billing summary retrieved successfully",
    )


@router.post("/checkout")
async def create_checkout(
    payload: CheckoutRequest,
    current_user: AdminUserDep,
) -> dict:
    """Start a new subscription, upgrade, interval change, or top-up purchase."""
    assert current_user.org_id is not None
    result = await billing_service.checkout(current_user.org_id, payload)
    return success_response(
        data=result.model_dump(mode="json"),
        message="Checkout processed successfully",
    )


@router.post("/downgrade")
async def schedule_downgrade(
    payload: DowngradeRequest,
    current_user: AdminUserDep,
) -> dict:
    """Schedule a plan downgrade for the next billing renewal."""
    assert current_user.org_id is not None
    result = await billing_service.schedule_downgrade(current_user.org_id, payload)
    return success_response(
        data=result.model_dump(mode="json"),
        message="Downgrade scheduled for next billing cycle",
    )


@router.post("/cancel")
async def schedule_cancellation(
    current_user: AdminUserDep,
) -> dict:
    """Schedule subscription cancellation at the end of the current billing period."""
    assert current_user.org_id is not None
    result = await billing_service.schedule_cancellation(current_user.org_id)
    return success_response(
        data=result.model_dump(mode="json"),
        message="Subscription cancellation scheduled at period end",
    )


@router.post("/webhooks/{provider}")
async def receive_billing_webhook(
    provider: str,
    request: Request,
) -> dict:
    """Receive, verify, deduplicate, and process a normalized billing webhook."""
    declared = request.headers.get("content-length")
    if (
        declared
        and declared.isdigit()
        and int(declared) > _MAX_BILLING_WEBHOOK_BODY_BYTES
    ):
        raise BadRequestException("Webhook payload exceeds maximum allowed size")

    raw_body = await request.body()
    if len(raw_body) > _MAX_BILLING_WEBHOOK_BODY_BYTES:
        raise BadRequestException("Webhook payload exceeds maximum allowed size")

    result = await billing_service.process_webhook(
        provider_name=provider,
        raw_body=raw_body,
        headers=request.headers,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Webhook processed",
    )
