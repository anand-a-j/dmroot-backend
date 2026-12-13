"""API & security tests for billing endpoints, RBAC, tenant isolation, client manipulation, and Instagram authorize gate."""

from __future__ import annotations

import hashlib
import hmac
import json
from uuid import uuid4

import asyncpg
import httpx
import pytest

from app.core.config import settings
from app.core.enum.user_role import UserRole
from app.core.security import encrypt_token
from app.main import app


def _signed_webhook(body: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode("utf-8")
    assert settings.billing_webhook_secret is not None
    sig = hmac.new(
        settings.billing_webhook_secret.get_secret_value().encode("utf-8"),
        raw,
        hashlib.sha256,
    ).hexdigest()
    return raw, {
        "Content-Type": "application/json",
        "X-Billing-Signature": f"sha256={sig}",
    }


async def test_billing_api_endpoints_rbac_and_security(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    org_a = await org_factory("Org A")
    org_b = await org_factory("Org B")

    admin_a = await user_factory(org_id=org_a, role=UserRole.ADMIN.value)
    member_a = await user_factory(org_id=org_a, role=UserRole.MEMBER.value)
    admin_b = await user_factory(org_id=org_b, role=UserRole.ADMIN.value)
    superadmin = await user_factory(org_id=None, role=UserRole.PLATFORM_ADMIN.value)

    starter_inr = str(seed_catalog["prices"][("starter", "INR", "monthly")]["id"])
    pro_inr = str(seed_catalog["prices"][("pro", "INR", "monthly")]["id"])

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. GET /api/v1/billing/plans filters by currency and excludes hidden plans
        resp = await client.get("/api/v1/billing/plans?currency=INR")
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        plan_codes = [p["code"] for p in body["data"]]
        assert "starter" in plan_codes
        assert "pro" in plan_codes
        assert "business" in plan_codes
        assert "free_trial" not in plan_codes
        for plan in body["data"]:
            assert all(pr["currency"] == "INR" for pr in plan["prices"])

        # 2. Unauthenticated checkout blocked (401)
        unauth = await client.post(
            "/api/v1/billing/checkout",
            json={
                "checkout_type": "subscription",
                "plan_price_id": starter_inr,
                "idempotency_key": "unauth-1",
            },
        )
        assert unauth.status_code == 401

        # 3. Member cannot checkout, downgrade, cancel, or call internal admin endpoint (403)
        for path, payload in (
            (
                "/api/v1/billing/checkout",
                {
                    "checkout_type": "subscription",
                    "plan_price_id": starter_inr,
                    "idempotency_key": "member-try-1",
                },
            ),
            ("/api/v1/billing/downgrade", {"target_plan_price_id": starter_inr}),
            ("/api/v1/billing/cancel", None),
            (
                "/api/v1/internal/admin/billing/assign",
                {"org_id": str(org_a), "action": "revoke_overrides"},
            ),
        ):
            r = await client.post(path, json=payload, headers=member_a["headers"])
            assert r.status_code == 403

        # 4. Org admin cannot call superadmin endpoint (403)
        admin_internal = await client.post(
            "/api/v1/internal/admin/billing/assign",
            json={"org_id": str(org_a), "action": "revoke_overrides"},
            headers=admin_a["headers"],
        )
        assert admin_internal.status_code == 403

        # 5. Client amount & org_id manipulation rejected cleanly (422 extra="forbid")
        tamper_amount = await client.post(
            "/api/v1/billing/checkout",
            json={
                "checkout_type": "subscription",
                "plan_price_id": pro_inr,
                "idempotency_key": "tamper-amt-1",
                "amount": 1,
            },
            headers=admin_a["headers"],
        )
        assert tamper_amount.status_code == 422

        tamper_org = await client.post(
            "/api/v1/billing/checkout",
            json={
                "checkout_type": "subscription",
                "plan_price_id": pro_inr,
                "idempotency_key": "tamper-org-1",
                "org_id": str(org_b),
            },
            headers=admin_a["headers"],
        )
        assert tamper_org.status_code == 422

        # 6. Admin A checks out Pro plan (authoritative DB amount = 249900)
        chk = await client.post(
            "/api/v1/billing/checkout",
            json={
                "checkout_type": "subscription",
                "plan_price_id": pro_inr,
                "idempotency_key": "org-a-pro-1",
            },
            headers=admin_a["headers"],
        )
        assert chk.status_code == 200
        chk_data = chk.json()["data"]
        assert chk_data["status"] == "activated"
        assert chk_data["bypassed"] is True
        assert chk_data["amount"] == 249900

        # 7. Member A can view Org A's summary; Org B sees NO subscription (cross-tenant isolation)
        sum_a = await client.get("/api/v1/billing/summary", headers=member_a["headers"])
        assert sum_a.status_code == 200
        assert sum_a.json()["data"]["plan_code"] == "pro"

        sum_b = await client.get("/api/v1/billing/summary", headers=admin_b["headers"])
        assert sum_b.status_code == 200
        assert sum_b.json()["data"]["has_subscription"] is False

        # 8. Admin A schedules downgrade -> then cancels
        dg = await client.post(
            "/api/v1/billing/downgrade",
            json={"target_plan_price_id": starter_inr},
            headers=admin_a["headers"],
        )
        assert dg.status_code == 200
        assert dg.json()["data"]["pending_plan_code"] == "starter"

        cancel = await client.post("/api/v1/billing/cancel", headers=admin_a["headers"])
        assert cancel.status_code == 200
        assert cancel.json()["data"]["cancel_at_period_end"] is True

        # 9. Superadmin login + manual assignment works for Org B!
        login_res = await client.post(
            "/api/v1/auth/login",
            json={"email": superadmin["email"], "password": "TestPass123"},
        )
        assert login_res.status_code == 200
        super_token = login_res.json()["data"]["access_token"]

        assign_b = await client.post(
            "/api/v1/internal/admin/billing/assign",
            json={
                "org_id": str(org_b),
                "action": "assign_plan",
                "plan_code": "starter",
                "currency": "USD",
                "amount": 0,
                "reason": "Partner comped account",
            },
            headers={"Authorization": f"Bearer {super_token}"},
        )
        assert assign_b.status_code == 200
        assert assign_b.json()["data"]["status"] == "completed"

        # 10. Instagram authorize endpoint enforces ig.accounts limit
        # Org B is on Starter (limit 1) with 0 accounts -> allowed (200)
        ig_ok = await client.get(
            "/api/v1/connected-accounts/instagram/authorize?login_setup=instagram_login",
            headers=admin_b["headers"],
        )
        assert ig_ok.status_code == 200
        assert "authorization_url" in ig_ok.json()["data"]

        # Insert 1 active IG account for Org B -> second /authorize blocked with 403 QUOTA_EXCEEDED
        await db_pool.execute(
            """
            INSERT INTO connected_accounts (
                id, org_id, connected_by_user_id, platform, platform_account_id,
                access_token_encrypted, status
            )
            VALUES ($1, $2, $3, 'instagram', $4, $5, 'active')
            """,
            uuid4(),
            org_b,
            admin_b["id"],
            f"ig_b_{uuid4().hex[:8]}",
            encrypt_token("tok"),
        )
        ig_blocked = await client.get(
            "/api/v1/connected-accounts/instagram/authorize?login_setup=instagram_login",
            headers=admin_b["headers"],
        )
        assert ig_blocked.status_code == 403
        assert ig_blocked.json()["error"]["code"] == "QUOTA_EXCEEDED"

        # 11. Webhook endpoint rejects invalid signature (403) and accepts valid signature (200)
        bad_wh = await client.post(
            "/api/v1/billing/webhooks/mock",
            content=b'{"event_id":"e_bad","event_type":"subscription.renewed","data":{}}',
            headers={"X-Billing-Signature": "sha256=wrong"},
        )
        assert bad_wh.status_code == 403

        sub_a_prov_id = await db_pool.fetchval(
            "SELECT provider_subscription_id FROM org_subscriptions WHERE org_id = $1 AND status = 'active'",
            org_a,
        )
        evt_id = f"api_evt_{uuid4().hex[:8]}"
        raw, wh_headers = _signed_webhook(
            {
                "event_id": evt_id,
                "event_type": "subscription.past_due",
                "created_at": "2027-01-01T00:00:00Z",
                "data": {"provider_subscription_id": sub_a_prov_id},
            }
        )
        good_wh = await client.post(
            "/api/v1/billing/webhooks/mock",
            content=raw,
            headers=wh_headers,
        )
        assert good_wh.status_code == 200
        assert good_wh.json()["data"]["status"] == "processed"

        await db_pool.execute(
            "DELETE FROM billing_webhook_events WHERE provider_event_id = $1", evt_id
        )
