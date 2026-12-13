"""Shared pytest fixtures for DMRoot billing & entitlement tests."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from cryptography.fernet import Fernet

# Configure isolated test environment BEFORE importing app settings/modules.
os.environ["APP_ENV"] = "testing"
os.environ["DB_HOST"] = os.environ.get("TEST_DB_HOST", "127.0.0.1")
os.environ["DB_NAME"] = os.environ.get("TEST_DB_NAME", "dmroot_test")
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
os.environ["META_API_VERSION"] = "v22.0"
os.environ["PAYMENT_PROVIDER"] = "mock"
os.environ["BILLING_GRACE_PERIOD_DAYS"] = "3"
os.environ["BILLING_TRIAL_DAYS"] = "14"
os.environ["BILLING_WEBHOOK_SECRET"] = "test-billing-webhook-secret-12345"
os.environ["TOKEN_ENCRYPTION_KEYS"] = Fernet.generate_key().decode("ascii")
os.environ["META_OAUTH_REDIRECT_URI"] = "http://localhost:8000/api/v1/connected-accounts/instagram/callback"
os.environ["META_WEBHOOK_VERIFY_TOKEN"] = "test-meta-verify-token"
os.environ["INSTAGRAM_APP_ID"] = "test-ig-app-id"
os.environ["INSTAGRAM_APP_SECRET"] = "test-ig-app-secret"

import asyncpg
import pytest
import pytest_asyncio

from app.core import config as core_config
from app.core.database import close_pool, get_pool, init_pool
from app.core.enum.user_role import UserRole
from app.core.redis import close_redis, get_redis
from app.core.security import create_access_token, hash_password

# Ensure settings singleton reflects the test env vars above.
core_config.get_settings.cache_clear()
core_config.settings = core_config.get_settings()


@pytest_asyncio.fixture
async def db_pool() -> asyncpg.Pool:
    """Initialize asyncpg pool against dmroot_test and flush isolated Redis DB 15."""
    await close_pool()
    await close_redis()
    await init_pool()
    pool = get_pool()
    try:
        await get_redis().flushdb()
    except Exception:
        pass
    yield pool
    try:
        await get_redis().flushdb()
    except Exception:
        pass
    await close_redis()
    await close_pool()


@pytest_asyncio.fixture
async def org_factory(db_pool: asyncpg.Pool):
    """Create isolated test organizations (auto-cleaned after test)."""
    created_orgs: list[UUID] = []

    async def _create(name: str = "Test Org") -> UUID:
        org_id = uuid4()
        await db_pool.execute(
            """
            INSERT INTO organizations (id, name, status)
            VALUES ($1, $2, 'active')
            """,
            org_id,
            name,
        )
        created_orgs.append(org_id)
        return org_id

    yield _create

    for org_id in reversed(created_orgs):
        await db_pool.execute("DELETE FROM usage_events WHERE org_id = $1", org_id)
        await db_pool.execute("DELETE FROM usage_periods WHERE org_id = $1", org_id)
        await db_pool.execute(
            "DELETE FROM org_entitlement_overrides WHERE org_id = $1", org_id
        )
        await db_pool.execute("DELETE FROM topup_purchases WHERE org_id = $1", org_id)
        await db_pool.execute("DELETE FROM org_subscriptions WHERE org_id = $1", org_id)
        await db_pool.execute("DELETE FROM connected_accounts WHERE org_id = $1", org_id)
        await db_pool.execute("DELETE FROM users WHERE org_id = $1", org_id)
        await db_pool.execute("DELETE FROM organizations WHERE id = $1", org_id)


@pytest_asyncio.fixture
async def user_factory(db_pool: asyncpg.Pool):
    """Create test users (platform_admin, admin, member) with valid JWT bearer tokens."""
    created_users: list[UUID] = []
    cached_hash = await hash_password("TestPass123")

    async def _create(
        *,
        org_id: UUID | None,
        role: str = UserRole.ADMIN.value,
        email: str | None = None,
        full_name: str = "Test User",
        status: str = "active",
    ) -> dict[str, Any]:
        user_id = uuid4()
        user_email = (email or f"user-{user_id.hex[:10]}@example.com").lower()
        await db_pool.execute(
            """
            INSERT INTO users (id, org_id, full_name, email, password_hash, role, status)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            user_id,
            org_id,
            full_name,
            user_email,
            cached_hash,
            role,
            status,
        )
        created_users.append(user_id)
        token = create_access_token(user_id)
        return {
            "id": user_id,
            "org_id": org_id,
            "email": user_email,
            "role": role,
            "token": token,
            "headers": {"Authorization": f"Bearer {token}"},
        }

    yield _create

    for user_id in reversed(created_users):
        await db_pool.execute("DELETE FROM refresh_tokens WHERE user_id = $1", user_id)
        await db_pool.execute("DELETE FROM users WHERE id = $1", user_id)


@pytest_asyncio.fixture
async def seed_catalog(db_pool: asyncpg.Pool) -> dict[str, Any]:
    """Fetch seeded plan IDs, price IDs, and top-up product IDs from dmroot_test."""
    plans_rows = await db_pool.fetch("SELECT id, code FROM plans")
    plans = {row["code"]: row["id"] for row in plans_rows}

    prices_rows = await db_pool.fetch(
        """
        SELECT pp.id, p.code AS plan_code, pp.currency, pp.billing_interval, pp.provider, pp.amount
        FROM plan_prices pp
        JOIN plans p ON p.id = pp.plan_id
        WHERE pp.is_active = TRUE
        """
    )
    prices: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in prices_rows:
        prices[(row["plan_code"], row["currency"], row["billing_interval"])] = dict(row)

    topup_rows = await db_pool.fetch(
        """
        SELECT id, feature_code, quantity, currency, amount, provider, provider_product_id
        FROM topup_products
        WHERE is_active = TRUE
        """
    )
    topups = {row["provider_product_id"]: dict(row) for row in topup_rows}

    return {"plans": plans, "prices": prices, "topups": topups}


def utc_now() -> datetime:
    return datetime.now(UTC)


def days_ago(n: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=n)


def days_from_now(n: int) -> datetime:
    return datetime.now(UTC) + timedelta(days=n)
