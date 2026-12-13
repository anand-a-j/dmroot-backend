"""
Entitlement-enforced Instagram automation activation & DM dispatch helpers.

Wires `EntitlementService` cleanly into:
1. `ig.automations_active` — atomic transactional enforcement when activating automations.
2. `ig.dm_sent` — atomic reserve -> Instagram delivery -> commit / release / retain workflow.

Workers must NEVER bypass EntitlementService or duplicate quota logic inside Meta clients.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from uuid import UUID

import asyncpg

from app.core.database import get_pool
from app.core.enum.billing import UsageEventStatus
from app.core.exceptions import InvalidStateTransitionException, NotFoundException
from app.core.security import decrypt_token
from app.integrations.instagram.client import InstagramClient, SendResult
from app.integrations.meta.errors import (
    MetaAuthError,
    MetaInvalidRequestError,
    MetaOwnerDisabledError,
    MetaPermissionError,
    MetaRateLimitError,
    MetaTransientError,
    MetaTransportError,
    MetaWindowClosedError,
)
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.entitlements.schemas import ResolvedEntitlement
from app.modules.entitlements.service import entitlement_service

logger = logging.getLogger(__name__)

FEATURE_IG_AUTOMATIONS_ACTIVE = "ig.automations_active"
FEATURE_IG_DM_SENT = "ig.dm_sent"

# Errors where Meta definitively rejected the send (no DM was delivered -> safe to release).
DEFINITIVE_DELIVERY_FAILURE_ERRORS = (
    MetaAuthError,
    MetaPermissionError,
    MetaWindowClosedError,
    MetaOwnerDisabledError,
    MetaInvalidRequestError,
    MetaRateLimitError,
)

# Errors where Meta delivery outcome is uncertain (network timeout / 5xx -> MUST retain).
UNCERTAIN_DELIVERY_ERRORS = (
    MetaTransportError,
    MetaTransientError,
)


@dataclass(frozen=True, slots=True)
class DmDispatchOutcome:
    reservation_id: UUID
    status: UsageEventStatus
    message_id: str | None = None
    recipient_id: str | None = None
    already_delivered: bool = False


async def enforce_automation_activation_limit(
    conn: asyncpg.Connection,
    *,
    org_id: UUID,
    count_active_automations: Callable[[asyncpg.Connection], Awaitable[int]],
    delta: int = 1,
) -> ResolvedEntitlement:
    """
    Atomically enforce `ig.automations_active` inside the automation activation transaction.
    Prevents concurrent activation requests from exceeding the organization's plan limit.
    """
    return await entitlement_service.enforce_static_limit_in_tx(
        conn,
        org_id=org_id,
        feature_code=FEATURE_IG_AUTOMATIONS_ACTIVE,
        count_current=count_active_automations,
        delta=delta,
    )


async def dispatch_instagram_dm(
    *,
    org_id: UUID,
    connected_account_id: UUID,
    idempotency_key: str,
    text: str,
    comment_id: str | None = None,
    recipient_id: str | None = None,
    client_factory: Callable[..., InstagramClient] = InstagramClient,
) -> DmDispatchOutcome:
    """
    Execute the atomic DM dispatch workflow (Section 12.C):

    1. Validate organization & connected account ownership in PostgreSQL.
    2. Atomically reserve 1 unit of `ig.dm_sent` with `idempotency_key`.
       If the reservation was already committed on a prior Celery attempt, return
       idempotently without sending a duplicate DM.
    3. Attempt DM delivery via InstagramClient.
    4. On confirmed delivery acceptance -> commit reservation with message_id.
    5. On definitive delivery failure -> release reservation and re-raise.
    6. On uncertain delivery outcome (timeout / 5xx) -> RETAIN reservation and re-raise.
    """
    if (comment_id is None) == (recipient_id is None):
        raise ValueError("Specify exactly one of 'comment_id' or 'recipient_id'")

    # 1. Validate tenant & connected account ownership (active account only).
    token_ctx = await accounts_repo.get_token_context(
        get_pool(),
        org_id=org_id,
        account_id=connected_account_id,
    )
    if token_ctx is None:
        raise NotFoundException(
            "Active connected Instagram account not found for organization"
        )

    # 2. Atomic usage reservation.
    reservation = await entitlement_service.reserve_usage(
        org_id=org_id,
        feature_code=FEATURE_IG_DM_SENT,
        amount=1,
        idempotency_key=idempotency_key,
    )

    if reservation.reused and reservation.status is UsageEventStatus.COMMITTED:
        return DmDispatchOutcome(
            reservation_id=reservation.reservation_id,
            status=UsageEventStatus.COMMITTED,
            message_id=reservation.external_reference_id,
            already_delivered=True,
        )
    if reservation.reused and reservation.status is UsageEventStatus.RELEASED:
        raise InvalidStateTransitionException(
            "Cannot reuse a released DM usage reservation; start a new attempt key if retrying"
        )

    # 3. Attempt external Instagram delivery.
    client = client_factory(
        access_token=decrypt_token(token_ctx["ciphertext"]),
        login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
        account_id=token_ctx["platform_account_id"],
    )

    try:
        if comment_id is not None:
            send_result: SendResult = await client.send_private_reply(
                comment_id=comment_id,
                text=text,
            )
        else:
            assert recipient_id is not None
            send_result = await client.send_message(
                recipient_id=recipient_id,
                text=text,
            )
    except DEFINITIVE_DELIVERY_FAILURE_ERRORS:
        # 5. Definitive rejection: Meta did not send the message -> release reservation.
        await entitlement_service.release_usage(
            reservation_id=reservation.reservation_id,
            idempotency_key=f"release:{reservation.reservation_id}",
            org_id=org_id,
        )
        raise
    except UNCERTAIN_DELIVERY_ERRORS as exc:
        # 6. Uncertain delivery outcome: retain reservation until reconciliation.
        logger.warning(
            "ig_dm_delivery_outcome_uncertain_reservation_retained",
            extra={
                "org_id": str(org_id),
                "reservation_id": str(reservation.reservation_id),
                "error": type(exc).__name__,
            },
        )
        raise
    except Exception as exc:
        # Any unexpected transport/runtime exception is treated conservatively as uncertain.
        logger.warning(
            "ig_dm_delivery_unexpected_error_reservation_retained",
            extra={
                "org_id": str(org_id),
                "reservation_id": str(reservation.reservation_id),
                "error": type(exc).__name__,
            },
        )
        raise

    # 4. Confirmed acceptance -> commit reservation into consumed usage.
    committed = await entitlement_service.commit_usage(
        reservation_id=reservation.reservation_id,
        idempotency_key=f"commit:{reservation.reservation_id}",
        org_id=org_id,
        external_reference_id=send_result.message_id,
    )

    return DmDispatchOutcome(
        reservation_id=committed.reservation_id,
        status=committed.status,
        message_id=send_result.message_id,
        recipient_id=send_result.recipient_id,
        already_delivered=False,
    )
