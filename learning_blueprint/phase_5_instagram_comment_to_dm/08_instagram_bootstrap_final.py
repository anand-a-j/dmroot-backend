"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 8 (FINAL STARTUP WIRING)
===============================================================================
WHERE TO ADD / UPDATE:
    1. Replace `app/modules/instagram/bootstrap.py` with the code below.
    2. Call `register_instagram_plugin()` in BOTH startup entrypoints:
       A) `app/main.py` inside `lifespan(app)` right after `await init_pool()`:
              from app.modules.instagram.bootstrap import register_instagram_plugin
              register_instagram_plugin()
       B) `app/workers/runtime.py` inside `_startup()` right after `core_redis.get_redis()`:
              from app.modules.instagram.bootstrap import register_instagram_plugin
              register_instagram_plugin()
    3. Mount BOTH `automations_router` AND `instagram_router` in `app/api/v1/router.py`:
              from app.modules.automations.router import router as automations_router
              from app.modules.instagram.router import router as instagram_router
              ...
              api_router_v1.include_router(instagram_oauth_router)
              api_router_v1.include_router(instagram_router)         # <-- BEFORE connected_accounts_router!
              api_router_v1.include_router(connected_accounts_router)
              api_router_v1.include_router(automations_router)
              api_router_v1.include_router(webhooks_router)

WHAT THIS CODE DOES:
    Wires every Instagram plugin piece into the shared Automation Engine AND
    connects `AutomationExecutor.handle_inbound_event` to `webhooks/dispatcher.py`!
    Now an incoming Instagram comment webhook flows automatically all the way
    from Meta -> FastAPI -> PostgreSQL -> Celery -> Instagram Reply + Billing!
===============================================================================
"""

from __future__ import annotations

from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.actions import action_registry
from app.modules.automations.engine.executor import automation_executor
from app.modules.automations.engine.triggers import trigger_registry
from app.modules.automations.templates.registry import template_registry
from app.modules.instagram.actions.private_comment_reply import (
    PrivateCommentReplyAction,
)
from app.modules.instagram.actions.public_comment_reply import PublicCommentReplyAction
from app.modules.instagram.policy import InstagramPolicyEvaluator
from app.modules.instagram.templates.comment_to_dm import InstagramCommentToDmTemplate
from app.modules.instagram.triggers import InstagramCommentCreatedTrigger
from app.modules.webhooks.dispatcher import register_event_handler


def register_instagram_plugin() -> None:
    """
    Idempotently register the complete Instagram automation plugin and bind
    the shared AutomationExecutor to the inbound webhook dispatcher.
    """
    platform_policy_registry.register(InstagramPolicyEvaluator())
    template_registry.register(InstagramCommentToDmTemplate())
    trigger_registry.register(InstagramCommentCreatedTrigger())
    action_registry.register(PublicCommentReplyAction())
    action_registry.register(PrivateCommentReplyAction())
    register_event_handler(automation_executor.handle_inbound_event)
