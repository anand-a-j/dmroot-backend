"""
===============================================================================
LEARNING BLUEPRINT — PHASE 0, STEP 7
===============================================================================
WHERE TO ADD / UPDATE:
    app/api/v1/router.py

WHAT THIS CODE DOES:
    Mounts the existing `connected_accounts` router and `webhooks` router into
    the v1 API aggregator alongside `auth`, `billing`, `internal_billing`, and
    `instagram_oauth`.

WHY IT EXISTS:
    Without including `webhooks_router`, Meta's webhook verification and event
    POST requests to `/api/v1/webhooks/instagram` return 404.
    Notice route order: `instagram_oauth_router` (`/connected-accounts/instagram/*`)
    MUST be included BEFORE `connected_accounts_router` (`/connected-accounts/{account_id}`)
    so FastAPI matches `/connected-accounts/instagram/authorize` cleanly instead of
    trying to parse `"instagram"` as a UUID `account_id`!
===============================================================================
"""

from fastapi import APIRouter

from app.modules.auth.router import router as auth_router
from app.modules.billing.admin_router import router as internal_billing_router
from app.modules.billing.router import router as billing_router
from app.modules.connected_accounts.providers.instagram.oauth_router import (
    router as instagram_oauth_router,
)
from app.modules.connected_accounts.router import router as connected_accounts_router
from app.modules.webhooks.router import router as webhooks_router

api_router_v1 = APIRouter()

api_router_v1.include_router(auth_router)
api_router_v1.include_router(billing_router)
api_router_v1.include_router(internal_billing_router)

# IMPORTANT: Static prefix `/connected-accounts/instagram/*` BEFORE
# dynamic UUID path `/connected-accounts/{account_id}`!
api_router_v1.include_router(instagram_oauth_router)
api_router_v1.include_router(connected_accounts_router)
api_router_v1.include_router(webhooks_router)
