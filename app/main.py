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
from app.modules.automations.redirect_router import router as redirect_router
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


app.include_router(redirect_router)
app.include_router(api_router)