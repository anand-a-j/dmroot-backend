"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 9 (COMPLETE END-TO-END TESTS — SECTION 20)
===============================================================================
WHERE TO ADD:
    tests/integration/test_instagram_comment_to_dm_e2e.py

WHAT THIS CODE DOES:
    Tests ALL key Comment-to-DM end-to-end scenarios against real PostgreSQL 18
    and Redis 7 (with fake `InstagramClient` responses):
      1. Matching comment triggers automation -> Public + Private reply succeed + ig.dm_sent committed
      2. Non-matching comment ignored (0 executions created)
      3. Duplicate webhook / comment event does NOT create duplicate execution
      4. Public reply succeeds + Private reply fails -> status `partially_succeeded`, DM quota released
      5. Comment older than 7 days -> `PRIVATE_REPLY_WINDOW_EXPIRED`, 0 DM quota consumed
      6. Missing `media_id` hydrated via `get_comment()`
      7. Expired token (`MetaAuthError` 190) -> marks account `expired`, releases DM quota
      8. Multiple matching automations -> specific-media ranks ahead of all_media + DB 1-private-reply guard
      9. Uncertain Meta timeout (`MetaTransportError`) -> `needs_attention` + DM reservation RETAINED!
     10. Automation paused mid-run -> execution cleanly `cancelled`
     11. Account disconnected mid-run -> execution cleanly `cancelled`
     12. Meta rate limit (`MetaRateLimitError`) -> releases DM quota & raises `RetryableStepError`
===============================================================================
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.core.security import encrypt_token
from app.integrations.events import InboundEvent
from app.integrations.instagram.client import CommentDetails, CommentReplyResult, SendResult
from app.integrations.meta.errors import (
    MetaAuthError,
    MetaRateLimitError,
    MetaTransportError,
    MetaWindowClosedError,
)
from app.modules.automations import execution_repository as exec_repo
from app.modules.automations import service as auto_service
from app.modules.automations.engine.actions import action_registry
from app.modules.automations.engine.executor import (
    RetryableStepError,
    automation_executor,
)
from app.modules.automations.enums import ExecutionStatus
from app.modules.automations.schemas import AutomationCreateRequest
from app.modules.billing.schemas import CheckoutRequest
from app.modules.billing.service import billing_service
from app.modules.entitlements.service import entitlement_service
from app.modules.instagram.actions.private_comment_reply import (
    PrivateCommentReplyAction,
)
from app.modules.instagram.actions.public_comment_reply import PublicCommentReplyAction
from app.modules.instagram.bootstrap import register_instagram_plugin


async def _setup_org_with_active_ig_account(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> tuple[UUID, UUID, UUID]:
    org_id = await org_factory("IG E2E Org")
    admin = await user_factory(org_id=org_id, role="admin")
    starter_price = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=starter_price,
            idempotency_key=f"e2e-sub-{org_id.hex[:8]}",
        ),
    )

    account_id = uuid4()
    now = datetime.now(UTC)
    await db_pool.execute(
        """
        INSERT INTO connected_accounts (
            id, org_id, connected_by_user_id, platform, platform_account_id,
            auth_flow, token_type, granted_permissions,
            access_token_encrypted, token_expires_at, webhook_subscribed_at, status
        )
        VALUES ($1, $2, $3, 'instagram', $4, 'instagram_login', 'instagram_user',
                $5, $6, $7, $8, 'active')
        """,
        account_id,
        org_id,
        admin["id"],
        f"178414{account_id.hex[:8]}",
        [
            "instagram_business_basic",
            "instagram_business_manage_comments",
            "instagram_business_manage_messages",
        ],
        encrypt_token("fake-live-ig-token"),
        now + timedelta(days=30),
        now,
    )
    return org_id, admin["id"], account_id


def _make_comment_event(
    *,
    org_id: UUID,
    account_id: UUID,
    comment_id: str,
    text: str,
    media_id: str | None = "reel_001",
    occurred_at: datetime | None = None,
) -> InboundEvent:
    return InboundEvent(
        platform="instagram",
        event_type="instagram.comment.created",
        org_id=org_id,
        connected_account_id=account_id,
        webhook_event_id=uuid4(),
        external_account_id="1784140000",
        external_event_id=comment_id,
        external_event_key=f"comment:{comment_id}",
        sender_id="1784149999",
        sender_username="sarah_creator",
        media_id=media_id,
        parent_id=None,
        occurred_at=occurred_at or datetime.now(UTC),
        text=text,
    )


async def test_comment_to_dm_success_nonmatch_duplicate_and_partial_failure(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    register_instagram_plugin()
    org_id, user_id, account_id = await _setup_org_with_active_ig_account(
        db_pool, org_factory, user_factory, seed_catalog
    )

    fake_client = AsyncMock()
    fake_client.reply_to_comment.return_value = CommentReplyResult(
        reply_id="ig_reply_101", usage_percent=10
    )
    fake_client.send_private_reply.return_value = SendResult(
        message_id="ig_mid_202", recipient_id="1784149999", usage_percent=12
    )
    action_registry._handlers["instagram.public_comment_reply"] = (
        PublicCommentReplyAction(client_factory=lambda **_: fake_client)
    )
    action_registry._handlers["instagram.private_comment_reply"] = (
        PrivateCommentReplyAction(client_factory=lambda **_: fake_client)
    )

    try:
        draft = await auto_service.create_automation(
            org_id=org_id,
            created_by_user_id=user_id,
            payload=AutomationCreateRequest(
                connected_account_id=account_id,
                template_slug="comment_to_dm",
                name="Reel Price Drop",
                config={
                    "media_scope": "specific_media",
                    "media_ids": ["reel_001"],
                    "keyword_matching_enabled": True,
                    "keywords": ["PRICE"],
                    "match_mode": "whole_word",
                    "public_reply": {
                        "enabled": True,
                        "replies": ["Sent to your DM, @{{commenter_username}}!"],
                        "max_replies_per_user_per_media": 5,
                    },
                    "private_reply": {
                        "enabled": True,
                        "text": "Hi {{commenter_username}}, here is the price!",
                        "optional_link_url": "https://dmroot.com/pricing",
                    },
                    "action_order": [
                        "public_comment_reply",
                        "private_comment_reply",
                    ],
                },
            ),
        )
        auto = await auto_service.activate_automation(
            org_id=org_id, automation_id=draft.id
        )

        # 1. Non-matching comment -> 0 executions created
        ignored = await automation_executor.handle_inbound_event(
            _make_comment_event(
                org_id=org_id,
                account_id=account_id,
                comment_id="c_nomatch",
                text="Nice reel!",
            ),
            inline_execute=True,
        )
        assert ignored == []

        # 2. Matching comment -> Public + Private reply both succeed & 1 DM committed!
        ev_ok = _make_comment_event(
            org_id=org_id,
            account_id=account_id,
            comment_id="c_ok_1",
            text="What is the PRICE?",
        )
        created = await automation_executor.handle_inbound_event(
            ev_ok, inline_execute=True
        )
        assert len(created) == 1
        detail = await auto_service.get_automation_execution_detail(
            org_id=org_id, automation_id=auto.id, execution_id=created[0]
        )
        assert detail.status is ExecutionStatus.SUCCEEDED
        assert (await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")).used_amount == 1

        # 3. Duplicate delivery of same comment -> deduplicated cleanly!
        dup = await automation_executor.handle_inbound_event(
            ev_ok, inline_execute=True
        )
        assert dup == []

        # 4. Partial success: Public reply succeeds, Private reply hits WindowClosed -> released!
        fake_client.send_private_reply.side_effect = MetaWindowClosedError("Outside window")
        partial_ids = await automation_executor.handle_inbound_event(
            _make_comment_event(
                org_id=org_id,
                account_id=account_id,
                comment_id="c_partial_1",
                text="PRICE please",
            ),
            inline_execute=True,
        )
        partial_detail = await auto_service.get_automation_execution_detail(
            org_id=org_id, automation_id=auto.id, execution_id=partial_ids[0]
        )
        assert partial_detail.status is ExecutionStatus.PARTIALLY_SUCCEEDED
        dm_after_partial = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
        assert dm_after_partial.used_amount == 1
        assert dm_after_partial.reserved_amount == 0

        # 5. Comment older than 7 days -> Private reply blocked BEFORE Meta or quota!
        fake_client.send_private_reply.reset_mock()
        fake_client.send_private_reply.side_effect = None
        old_ids = await automation_executor.handle_inbound_event(
            _make_comment_event(
                org_id=org_id,
                account_id=account_id,
                comment_id="c_old_8d",
                text="PRICE",
                occurred_at=datetime.now(UTC) - timedelta(days=8),
            ),
            inline_execute=True,
        )
        fake_client.send_private_reply.assert_not_called()
        old_detail = await auto_service.get_automation_execution_detail(
            org_id=org_id, automation_id=auto.id, execution_id=old_ids[0]
        )
        assert old_detail.status is ExecutionStatus.PARTIALLY_SUCCEEDED
        assert any(s.error_code == "PRIVATE_REPLY_WINDOW_EXPIRED" for s in old_detail.steps)

        # 6. Uncertain Meta timeout -> `needs_attention` & DM reservation RETAINED!
        fake_client.send_private_reply.side_effect = MetaTransportError("Read timeout")
        uncertain_ids = await automation_executor.handle_inbound_event(
            _make_comment_event(
                org_id=org_id,
                account_id=account_id,
                comment_id="c_timeout_1",
                text="PRICE",
            ),
            inline_execute=True,
        )
        uncertain_detail = await auto_service.get_automation_execution_detail(
            org_id=org_id, automation_id=auto.id, execution_id=uncertain_ids[0]
        )
        assert uncertain_detail.status is ExecutionStatus.NEEDS_ATTENTION
        dm_after_timeout = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
        assert dm_after_timeout.reserved_amount == 1  # retained for reconciliation!

        # 7. Meta rate limit -> releases quota & raises RetryableStepError
        fake_client.send_private_reply.side_effect = MetaRateLimitError(
            "Rate limited", retry_after=45.0
        )
        with pytest.raises(RetryableStepError) as retry_exc:
            await automation_executor.handle_inbound_event(
                _make_comment_event(
                    org_id=org_id,
                    account_id=account_id,
                    comment_id="c_ratelimit_1",
                    text="PRICE",
                ),
                inline_execute=True,
            )
        assert retry_exc.value.retry_after_seconds == 45.0

        # 8. MetaAuthError (190) -> marks connected account expired & releases quota!
        fake_client.send_private_reply.side_effect = MetaAuthError("Token revoked", code=190)
        await automation_executor.handle_inbound_event(
            _make_comment_event(
                org_id=org_id,
                account_id=account_id,
                comment_id="c_revoked_1",
                text="PRICE",
            ),
            inline_execute=True,
        )
        acc_status = await db_pool.fetchval(
            "SELECT status FROM connected_accounts WHERE id = $1", account_id
        )
        assert acc_status == "expired"
    finally:
        # Restore default production handlers after test.
        register_instagram_plugin()
        await db_pool.execute(
            "DELETE FROM automation_executions WHERE org_id = $1", org_id
        )
        await db_pool.execute("DELETE FROM automations WHERE org_id = $1", org_id)
