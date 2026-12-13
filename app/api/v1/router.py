"""Aggregates all v1 module routers."""

from fastapi import APIRouter

from app.modules.auth.router import router as auth_router
from app.modules.billing.admin_router import router as internal_billing_router
from app.modules.billing.router import router as billing_router
from app.modules.connected_accounts.providers.instagram.oauth_router import (
    router as instagram_oauth_router,
)

api_router_v1 = APIRouter()

api_router_v1.include_router(auth_router)
api_router_v1.include_router(billing_router)
api_router_v1.include_router(internal_billing_router)
api_router_v1.include_router(instagram_oauth_router)
