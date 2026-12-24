# WHAT THIS CODE DOES:
#     Single idempotent startup function that registers all Instagram automation
#     components (policy evaluator + templates now; triggers & actions in Phase 5)
#     into the shared automation registries.

# WHY IT EXISTS:
#     Keeps dependency direction strictly ONE-WAY:
#       instagram -> automations  (ALLOWED)
#       automations -> instagram  (FORBIDDEN!)
#     When WhatsApp or Telegram are added in upcoming pharse, they each get their own
#     `bootstrap.py` called right next to this one!

# WHERE TO CALL THIS AT STARTUP:
#     1. In `app/main.py` inside `lifespan(app)` right after `await init_pool()`:
#            from app.modules.instagram.bootstrap import register_instagram_plugin
#            register_instagram_plugin()
#     2. In `app/workers/runtime.py` inside `_startup()`:
#            from app.modules.instagram.bootstrap import register_instagram_plugin
#            register_instagram_plugin()


from __future__ import annotations

from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.templates.registry import template_registry
from app.modules.instagram.policy import InstagramPolicyEvaluator
from app.modules.instagram.templates.comment_to_dm import InstagramCommentToDmTemplate


def register_instagram_plugin() -> None:
    """Register Instagram policy evaluator and templates into the shared engine."""
    platform_policy_registry.register(InstagramPolicyEvaluator())
    template_registry.register(InstagramCommentToDmTemplate())
    # In next pharses will also register more actions and triggers
    