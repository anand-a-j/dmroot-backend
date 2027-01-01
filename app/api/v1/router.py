"""Aggregates all v1 module routers."""

from fastapi import APIRouter

from app.modules.auth.router import router as auth_router
from app.modules.automations.router import router as automations_router
from app.modules.billing.admin_router import router as internal_billing_router
from app.modules.billing.router import router as billing_router
from app.modules.connected_accounts.providers.instagram.oauth_router import (
    router as instagram_oauth_router,
)
from app.modules.connected_accounts.router import router as connected_accounts_router
from app.modules.contacts.router import router as contacts_router
from app.modules.instagram.router import router as instagram_router
from app.modules.webhooks.router import router as webhooks_router

api_router_v1 = APIRouter()

api_router_v1.include_router(auth_router)
api_router_v1.include_router(billing_router)
api_router_v1.include_router(internal_billing_router)

# IMPORTANT: Static prefixes `/connected-accounts/instagram/*` MUST come BEFORE
# dynamic UUID path `/connected-accounts/{account_id}`!
api_router_v1.include_router(instagram_oauth_router)
api_router_v1.include_router(instagram_router)
api_router_v1.include_router(connected_accounts_router)

api_router_v1.include_router(automations_router)
api_router_v1.include_router(contacts_router)
api_router_v1.include_router(webhooks_router)
