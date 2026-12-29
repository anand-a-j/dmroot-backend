"""
===============================================================================
PHASE 5.5 — STEP 2: STARTUP & ROUTER WIRING (FastAPI + Celery Worker + Health)
===============================================================================

WHERE TO ADD / UPDATE:
    1. `app/main.py`
       - Pass `settings.log_level` into `setup_logging(...)`.
       - Call `register_instagram_plugin()` inside `lifespan(app)` after `init_pool()`.
       - Add `CORSMiddleware` using `settings.cors_origin_list`.
       - Add `GET /health` endpoint checking PostgreSQL (`SELECT 1`) + Redis (`PING`)
         + registered plugin count!
    2. `app/api/v1/router.py`
       - Mount `instagram_router` RIGHT AFTER `instagram_oauth_router` and BEFORE
         `connected_accounts_router`! (Critical route precedence rule!)
       - Mount `automations_router`!
    3. `app/workers/runtime.py`
       - Call `register_instagram_plugin()` inside `_startup()`!
         WITHOUT THIS, Celery workers receive Instagram comment webhooks and
         silently do NOTHING because `webhooks/dispatcher.py` has 0 handlers!
    4. `app/workers/celery_app.py`
       - Fix the docstring worker command so it includes ALL 3 queues:
         `-Q webhooks,automations,default` (plus `-P solo` on Windows).

WHY IT EXISTS:
    FastAPI and Celery run in SEPARATE OS processes! Registering plugins inside
    `app/main.py` only registers them in the API process — Celery workers start
    from `app/workers/celery_app.py` and run `app/workers/runtime.py:_startup()`,
    so BOTH entrypoints MUST register the Instagram plugin!
===============================================================================
"""

from __future__ import annotations

# =============================================================================
# FILE 1 — DROP-IN REPLACEMENT FOR `app/main.py`
# =============================================================================
MAIN_PY_REFERENCE = '''
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.api.router import api_router
from app.core.config import settings
from app.core.database import close_pool, get_pool, init_pool
from app.core.exception_handlers import (
    app_exception_handler,
    http_exception_handler,
    unexpected_exception_handler,
    validation_exception_handler,
)
from app.core.exceptions import AppException
from app.core.logging import setup_logging
from app.core.redis import close_redis, get_redis
from app.core.responses import success_response
from app.middleware.request_logging import request_logging_middleware
from app.modules.automations.templates.registry import template_registry
from app.modules.instagram.bootstrap import register_instagram_plugin

setup_logging(settings.app_env, settings.log_level)
logger = logging.getLogger(__name__)

is_production = settings.app_env == "production"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # 1. Open PostgreSQL pool
    await init_pool()
    # 2. Register platform automation plugins (Instagram now; WhatsApp/Telegram later)
    register_instagram_plugin()
    logger.info(
        "%s started (env=%s, templates=%d)",
        settings.app_name,
        settings.app_env,
        len(template_registry.list_all()),
    )
    yield
    # Clean shutdown
    await close_redis()
    await close_pool()
    logger.info("%s stopped", settings.app_name)


app = FastAPI(
    title=settings.app_name,
    debug=settings.debug,
    lifespan=lifespan,
    # Hide interactive API docs in production
    docs_url=None if is_production else "/docs",
    redoc_url=None,
    openapi_url=None if is_production else "/openapi.json",
)


# Error handlers: every error returns the same JSON envelope
app.add_exception_handler(AppException, app_exception_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)
app.add_exception_handler(Exception, unexpected_exception_handler)


# CORS: allows frontend dashboard (localhost:3000 in dev, HTTPS domain in prod)
if settings.cors_origin_list:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )


# Middleware: request ID + request logging
app.middleware("http")(request_logging_middleware)


@app.get("/health", tags=["system"])
async def health_check() -> JSONResponse:
    """
    Lightweight readiness check verifying PostgreSQL and Redis connectivity.
    Returns 200 when healthy, 503 if a core dependency is unreachable.
    """
    db_status = "ok"
    redis_status = "ok"

    try:
        await get_pool().fetchval("SELECT 1")
    except Exception:
        logger.exception("health_check_postgres_failed")
        db_status = "error"

    try:
        await get_redis().ping()
    except Exception:
        logger.exception("health_check_redis_failed")
        redis_status = "error"

    healthy = db_status == "ok" and redis_status == "ok"
    payload = success_response(
        data={
            "status": "healthy" if healthy else "degraded",
            "environment": settings.app_env,
            "database": db_status,
            "redis": redis_status,
            "registered_templates": len(template_registry.list_all()),
        },
        message="Service is healthy" if healthy else "Service is degraded",
    )
    return JSONResponse(status_code=200 if healthy else 503, content=payload)


app.include_router(api_router)
'''


# =============================================================================
# FILE 2 — DROP-IN REPLACEMENT FOR `app/api/v1/router.py`
# =============================================================================
API_V1_ROUTER_REFERENCE = '''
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
api_router_v1.include_router(webhooks_router)
'''


# =============================================================================
# FILE 3 — UPDATE `_startup()` IN `app/workers/runtime.py`
# =============================================================================
# Open `app/workers/runtime.py`, import `register_instagram_plugin` and `setup_logging`,
# and update `_startup()` like this:
#
#     from app.core.config import settings
#     from app.core.logging import setup_logging
#     from app.modules.instagram.bootstrap import register_instagram_plugin
#
#     async def _startup() -> None:
#         setup_logging(settings.app_env, settings.log_level)
#         await core_database.init_pool()
#         core_database.get_pool()
#         core_redis.get_redis()
#         # CRITICAL: Registers triggers, actions, templates, AND connects
#         # AutomationExecutor.handle_inbound_event to webhooks/dispatcher.py!
#         register_instagram_plugin()
#


# =============================================================================
# FILE 4 — UPDATE DOCSTRING IN `app/workers/celery_app.py`
# =============================================================================
# Change line 6 of `app/workers/celery_app.py` from:
#     celery -A app.workers.celery_app worker -Q webhooks,default -l info
# To:
#     celery -A app.workers.celery_app worker -Q webhooks,automations,default -l info
#
# (And remember: on Windows local dev, always add `-P solo`!)
