"""
Registers the complete Instagram automation plugin (policy, template v2,
triggers, async conditions, interactive DM actions) and connects the shared
AutomationExecutor to `app/modules/webhooks/dispatcher.py`.
"""

from __future__ import annotations

from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.actions import action_registry
from app.modules.automations.engine.conditions import condition_registry
from app.modules.automations.engine.executor import automation_executor
from app.modules.automations.engine.triggers import trigger_registry
from app.modules.automations.templates.registry import template_registry
from app.modules.instagram.actions.opening_dm import OpeningDmAction
from app.modules.instagram.actions.private_comment_reply import (
    PrivateCommentReplyAction,
)
from app.modules.instagram.actions.public_comment_reply import PublicCommentReplyAction
from app.modules.instagram.actions.send_follow_prompt_dm import (
    SendFollowPromptDmAction,
)
from app.modules.instagram.actions.send_link_dm import SendLinkDmAction
from app.modules.instagram.actions.send_text_dm import SendTextDmAction
from app.modules.instagram.conditions.follow_check import FollowCheckCondition
from app.modules.instagram.policy import InstagramPolicyEvaluator
from app.modules.instagram.templates.comment_to_dm import InstagramCommentToDmTemplate
from app.modules.instagram.triggers import (
    InstagramCommentCreatedTrigger,
    InstagramMessageReceivedTrigger,
    InstagramPostbackReceivedTrigger,
)
from app.modules.webhooks.dispatcher import register_event_handler


def register_instagram_plugin() -> None:
    """
    Idempotently register the complete Instagram automation plugin and bind
    the shared AutomationExecutor to the inbound webhook dispatcher.
    """
    platform_policy_registry.register(InstagramPolicyEvaluator())
    template_registry.register(InstagramCommentToDmTemplate())
    trigger_registry.register(InstagramCommentCreatedTrigger())
    trigger_registry.register(InstagramPostbackReceivedTrigger())
    trigger_registry.register(InstagramMessageReceivedTrigger())
    condition_registry.register(FollowCheckCondition())
    action_registry.register(PublicCommentReplyAction())
    action_registry.register(PrivateCommentReplyAction())
    action_registry.register(OpeningDmAction())
    action_registry.register(SendFollowPromptDmAction())
    action_registry.register(SendLinkDmAction())
    action_registry.register(SendTextDmAction())
    register_event_handler(automation_executor.handle_inbound_event)
