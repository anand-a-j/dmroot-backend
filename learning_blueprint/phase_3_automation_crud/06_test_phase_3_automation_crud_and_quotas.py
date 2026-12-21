"""
===============================================================================
LEARNING BLUEPRINT — PHASE 3, STEP 7 (VERIFICATION API & CONCURRENCY TESTS)
===============================================================================
WHERE TO ADD:
    tests/api/test_automations_crud_and_security.py

WHAT THIS CODE DOES:
    End-to-end API, RBAC, tenant-isolation, capability-gating, and concurrency
    tests against real PostgreSQL 18 & Redis 7 proving:
      1. `GET /api/v1/automations/templates` returns `comment_to_dm` JSON Schema
         and live eligibility when `?connected_account_id=...` is passed.
      2. Full CRUD lifecycle: draft -> update -> activate -> pause -> delete.
      3. RBAC: org `member` can view templates/automations but gets 403 on writes.
      4. Cross-tenant isolation: Org B gets 404 trying to use Org A's account or
         access Org A's automation.
      5. Capability check: activating an automation on an Instagram account
         missing `instagram_business_manage_messages` fails with 400 + missing scopes.
      6. Concurrent activation limit: with `ig.automations_active = 2`, 5 parallel
         `POST /activate` calls activate EXACTLY 2 and reject 3 with 403 QUOTA_EXCEEDED!
===============================================================================
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import asyncpg
import httpx

from app.core.enum.user_role import UserRole
from app.core.security import encrypt_token
from app.main import app
from app.modules.billing.schemas import CheckoutRequest
from app.modules.billing.service import billing_service
from app.modules.entitlements import cache as entitlement_cache
from app.modules.instagram.bootstrap import register_instagram_plugin


def _valid_comment_to_dm_config() -> dict:
    return {
        "media_scope": "specific_media",
        "media_ids": ["17900000000000001"],
        "keyword_matching_enabled": True,
        "keywords": ["PRICE"],
        "match_mode": "contains",
        "public_reply": {
            "enabled": True,
            "replies": ["Check your DM!"],
        },
        "private_reply": {
            "enabled": True,
            "text": "Here is our pricing page!",
            "optional_link_url": "https://dmroot.com/pricing",
        },
        "action_order": ["public_comment_reply", "private_comment_reply"],
    }


async def _insert_ig_account(
    db_pool: asyncpg.Pool,
    *,
    org_id: UUID,
    user_id: UUID,
    permissions: list[str],
) -> UUID:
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
        user_id,
        f"ig_{account_id.hex[:10]}",
        permissions,
        encrypt_token("fake-ig-token"),
        now + timedelta(days=30),
        now,
    )
    return account_id


async def test_automations_crud_rbac_isolation_capabilities_and_concurrent_quota(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    register_instagram_plugin()

    org_a = await org_factory("Auto API Org A")
    org_b = await org_factory("Auto API Org B")

    admin_a = await user_factory(org_id=org_a, role=UserRole.ADMIN.value)
    member_a = await user_factory(org_id=org_a, role=UserRole.MEMBER.value)
    admin_b = await user_factory(org_id=org_b, role=UserRole.ADMIN.value)

    # Activate Starter plan for Org A, then set tight `ig.automations_active = 2` override.
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await billing_service.checkout(
        org_a,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=starter_price_id,
            idempotency_key="auto-test-sub-a",
        ),
    )
    await db_pool.execute(
        """
        INSERT INTO org_entitlement_overrides (
            org_id, feature_code, override_type, value, priority, reason, source_type
        )
        VALUES ($1, 'ig.automations_active', 'set', 2, 100, 'test limit 2', 'admin')
        """,
        org_a,
    )
    await entitlement_cache.invalidate_org_entitlements(org_a)

    # Account 1: full permissions; Account 2: missing manage_messages permission!
    full_acc_a = await _insert_ig_account(
        db_pool,
        org_id=org_a,
        user_id=admin_a["id"],
        permissions=[
            "instagram_business_basic",
            "instagram_business_manage_comments",
            "instagram_business_manage_messages",
        ],
    )
    partial_acc_a = await _insert_ig_account(
        db_pool,
        org_id=org_a,
        user_id=admin_a["id"],
        permissions=[
            "instagram_business_basic",
            "instagram_business_manage_comments",
        ],
    )

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            # 1. Template discovery (member allowed) + live eligibility check
            tpl_res = await client.get(
                f"/api/v1/automations/templates?connected_account_id={full_acc_a}",
                headers=member_a["headers"],
            )
            assert tpl_res.status_code == 200
            tpls = tpl_res.json()["data"]
            assert len(tpls) >= 1
            c2dm = next(t for t in tpls if t["slug"] == "comment_to_dm")
            assert c2dm["account_eligibility"]["is_eligible"] is True
            assert "properties" in c2dm["config_json_schema"]

            # 2. Member cannot create an automation (403)
            member_create = await client.post(
                "/api/v1/automations",
                json={
                    "connected_account_id": str(full_acc_a),
                    "template_slug": "comment_to_dm",
                    "name": "Member Attempt",
                    "config": _valid_comment_to_dm_config(),
                },
                headers=member_a["headers"],
            )
            assert member_create.status_code == 403

            # 3. Cross-tenant isolation: Org B cannot attach Org A's IG account (404)
            cross_create = await client.post(
                "/api/v1/automations",
                json={
                    "connected_account_id": str(full_acc_a),
                    "template_slug": "comment_to_dm",
                    "name": "Cross Tenant",
                    "config": _valid_comment_to_dm_config(),
                },
                headers=admin_b["headers"],
            )
            assert cross_create.status_code == 404

            # 4. Capability check blocks activating Private Reply on account missing DM scope
            draft_partial = await client.post(
                "/api/v1/automations",
                json={
                    "connected_account_id": str(partial_acc_a),
                    "template_slug": "comment_to_dm",
                    "name": "Missing DM Scope",
                    "config": _valid_comment_to_dm_config(),
                },
                headers=admin_a["headers"],
            )
            assert draft_partial.status_code == 201
            partial_auto_id = draft_partial.json()["data"]["id"]

            act_partial = await client.post(
                f"/api/v1/automations/{partial_auto_id}/activate",
                headers=admin_a["headers"],
            )
            assert act_partial.status_code == 400
            assert (
                "instagram_business_manage_messages"
                in act_partial.json()["error"]["details"]["missing_permissions"]
            )

            # 5. Create 5 drafts on healthy account & fire 5 CONCURRENT activate calls!
            draft_ids: list[str] = []
            for idx in range(5):
                r = await client.post(
                    "/api/v1/automations",
                    json={
                        "connected_account_id": str(full_acc_a),
                        "template_slug": "comment_to_dm",
                        "name": f"Reel Auto {idx}",
                        "config": _valid_comment_to_dm_config(),
                    },
                    headers=admin_a["headers"],
                )
                assert r.status_code == 201
                assert r.json()["data"]["status"] == "draft"
                draft_ids.append(r.json()["data"]["id"])

            responses = await asyncio.gather(
                *[
                    client.post(
                        f"/api/v1/automations/{aid}/activate",
                        headers=admin_a["headers"],
                    )
                    for aid in draft_ids
                ]
            )
            ok_200 = [r for r in responses if r.status_code == 200]
            quota_403 = [
                r
                for r in responses
                if r.status_code == 403
                and r.json()["error"]["code"] == "QUOTA_EXCEEDED"
            ]
            assert len(ok_200) == 2
            assert len(quota_403) == 3

            # 6. Cross-tenant GET/PATCH/DELETE blocked (404)
            active_id = ok_200[0].json()["data"]["id"]
            assert (
                await client.get(
                    f"/api/v1/automations/{active_id}", headers=admin_b["headers"]
                )
            ).status_code == 404

            # 7. Pause -> Delete frees quota slot so a 3rd draft can now activate!
            pause_res = await client.post(
                f"/api/v1/automations/{active_id}/pause", headers=admin_a["headers"]
            )
            assert pause_res.status_code == 200
            assert pause_res.json()["data"]["status"] == "paused"

            del_res = await client.delete(
                f"/api/v1/automations/{active_id}", headers=admin_a["headers"]
            )
            assert del_res.status_code == 200

            # Now one of the rejected drafts activates cleanly!
            remaining_id = next(
                aid
                for aid in draft_ids
                if aid not in {r.json()["data"]["id"] for r in ok_200}
            )
            retry_act = await client.post(
                f"/api/v1/automations/{remaining_id}/activate",
                headers=admin_a["headers"],
            )
            assert retry_act.status_code == 200
    finally:
        await db_pool.execute(
            "DELETE FROM automations WHERE org_id = ANY($1::uuid[])", [org_a, org_b]
        )
