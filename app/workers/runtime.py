"""
Bridge between sync Celery tasks and async code.

asyncpg pools, the Redis client and the httpx client are all bound to the
event loop that created them. Calling ``asyncio.run()`` per task would create
a new loop each time and break them. So each worker process keeps ONE loop
for its whole life, creates the pools lazily on the first task (after the
process forked, which matters for prefork), and closes them at shutdown.

    result = run_async(some_coroutine())

ADAPT: the init/close function names below come from your app/core/database.py
and app/core/redis.py. Change only the four marked lines.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable
from typing import TypeVar

from celery.signals import worker_process_shutdown, worker_shutdown

from app.core import database as core_database
from app.core import redis as core_redis
from app.core.config import settings
from app.core.logging import setup_logging
from app.integrations.meta.http import close_http_client

logger = logging.getLogger(__name__)
T = TypeVar("T")

_loop: asyncio.AbstractEventLoop | None = None


async def _startup() -> None:
    from app.modules.instagram.bootstrap import register_instagram_plugin

    setup_logging(settings.app_env, settings.log_level)
    await core_database.init_pool()
    core_database.get_pool()
    core_redis.get_redis()
    # Registers triggers, conditions, actions, templates, AND connects
    # AutomationExecutor.handle_inbound_event to webhooks/dispatcher.py.
    register_instagram_plugin()


async def _shutdown() -> None:
    await close_http_client()
    await core_redis.close_redis()  # Adapt
    await core_database.close_pool()


def run_async(coro: Awaitable[T]) -> T:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
        _loop.run_until_complete(_startup())
        logger.info("worker_runtime_started")
    return _loop.run_until_complete(coro)


def _close_runtime(**_: object) -> None:
    global _loop
    if _loop is not None and not _loop.is_closed():
        try:
            _loop.run_until_complete(_shutdown())
        except Exception:
            logger.exception("worker_runtime_shutdown_failed")
        finally:
            _loop.close()
    _loop = None


# prefork pool: each child process; solo/threads pool: the main process.
worker_process_shutdown.connect(_close_runtime)
worker_shutdown.connect(_close_runtime)