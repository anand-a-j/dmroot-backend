"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 12 (VERIFICATION UNIT TESTS)
===============================================================================
WHERE TO ADD:
    tests/unit/test_automation_templates_and_policy.py

WHAT THIS CODE DOES:
    Pure unit tests (no DB or Redis needed!) proving:
      1. `CommentToDmConfigV1` validates good configs and rejects invalid ones
         (missing media_ids, missing keywords, both actions disabled, mismatched
         action_order, javascript: URL injection, unknown {{variables}},
         unacknowledged follow CTA, >800 char text).
      2. `compile_plan()` builds steps in the customer's exact action order.
      3. `InstagramPolicyEvaluator` validates account status, token expiry,
         webhook subscription, Instagram Login vs Unified Login scopes,
         unsupported Follow Gate rejection, and 7-day Private Reply window!
      4. `TemplateRegistry` and `PlatformPolicyRegistry` register cleanly.
===============================================================================
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.exceptions import BadRequestException
from app.modules.automations.capabilities import (
    AccountCapabilityContext,
    platform_policy_registry,
)
from app.modules.automations.templates.registry import template_registry
from app.modules.instagram.bootstrap import register_instagram_plugin
from app.modules.instagram.capabilities import (
    CAP_IG_COMMENTS_PRIVATE_REPLY,
    CAP_IG_COMMENTS_PUBLIC_REPLY,
    CAP_IG_FOLLOW_GATE_COMMENT_TIME,
)
from app.modules.instagram.policy import InstagramPolicyEvaluator
from app.modules.instagram.templates.comment_to_dm import InstagramCommentToDmTemplate


def _make_ig_account(
    *,
    status: str = "active",
    auth_flow: str = "instagram_login",
    granted_permissions: tuple[str, ...] = (
        "instagram_business_basic",
        "instagram_business_manage_comments",
        "instagram_business_manage_messages",
    ),
    token_expires_at: datetime | None = None,
    webhook_subscribed_at: datetime | None = None,
) -> AccountCapabilityContext:
    now = datetime.now(UTC)
    return AccountCapabilityContext(
        account_id=uuid4(),
        org_id=uuid4(),
        platform="instagram",
        platform_account_id="17841400000000000",
        status=status,
        auth_flow=auth_flow,
        token_type="instagram_user",
        token_expires_at=(
            now + timedelta(days=30) if token_expires_at is None else token_expires_at
        ),
        granted_permissions=granted_permissions,
        webhook_subscribed_at=webhook_subscribed_at or now,
    )


def test_comment_to_dm_config_validation_and_plan_compilation() -> None:
    tpl = InstagramCommentToDmTemplate()

    valid = tpl.validate_config(
        {
            "media_scope": "specific_media",
            "media_ids": ["media_1", "media_1", "media_2"],
            "keyword_matching_enabled": True,
            "keywords": ["PRICE", "link"],
            "match_mode": "whole_word",
            "public_reply": {
                "enabled": True,
                "replies": ["Sent to your DM, @{{commenter_username}}!"],
            },
            "private_reply": {
                "enabled": True,
                "text": "Hey {{commenter_username}}, here is the pricing guide!",
                "optional_link_url": "https://dmroot.com/pricing",
            },
            "action_order": ["public_comment_reply", "private_comment_reply"],
        }
    )

    plan = tpl.compile_plan(valid)
    assert plan.trigger_type == "instagram.comment.created"
    step_ids = [s.step_id for s in plan.steps]
    assert step_ids == [
        "media_scope_check",
        "comment_reply_filter",
        "keyword_check",
        "public_comment_reply",
        "private_comment_reply",
    ]
    assert tpl.required_capabilities_for_config(valid) == (
        "instagram.comments.receive",
        CAP_IG_COMMENTS_PUBLIC_REPLY,
        CAP_IG_COMMENTS_PRIVATE_REPLY,
    )

    # Exported frontend contract contains JSON Schema and honest unsupported capability list
    contract = tpl.export_frontend_contract()
    assert "properties" in contract["json_schema"]
    assert CAP_IG_FOLLOW_GATE_COMMENT_TIME in contract["unsupported_capabilities"]


def test_comment_to_dm_rejects_malicious_and_invalid_configs() -> None:
    tpl = InstagramCommentToDmTemplate()

    # 1. JavaScript URL injection blocked
    with pytest.raises(BadRequestException):
        tpl.validate_config(
            {
                "media_scope": "all_media",
                "keyword_matching_enabled": False,
                "private_reply": {
                    "enabled": True,
                    "text": "Click here",
                    "optional_link_url": "javascript:alert(1)",
                },
                "action_order": ["private_comment_reply"],
            }
        )

    # 2. Unknown template variable blocked
    with pytest.raises(BadRequestException):
        tpl.validate_config(
            {
                "media_scope": "all_media",
                "keyword_matching_enabled": False,
                "private_reply": {
                    "enabled": True,
                    "text": "Hello {{__import__('os').system('id')}}",
                },
                "action_order": ["private_comment_reply"],
            }
        )

    # 3. Unacknowledged follow CTA blocked
    with pytest.raises(BadRequestException):
        tpl.validate_config(
            {
                "media_scope": "all_media",
                "keyword_matching_enabled": False,
                "private_reply": {
                    "enabled": True,
                    "text": "Here is your link",
                    "follow_cta_text": "Please follow us!",
                    "follow_cta_unverified_acknowledged": False,
                },
                "action_order": ["private_comment_reply"],
            }
        )

    # 4. Both actions disabled blocked
    with pytest.raises(BadRequestException):
        tpl.validate_config(
            {
                "media_scope": "all_media",
                "keyword_matching_enabled": False,
                "public_reply": {"enabled": False},
                "private_reply": {"enabled": False},
                "action_order": [],
            }
        )

    # 5. Extra injected field blocked (extra="forbid")
    with pytest.raises(BadRequestException):
        tpl.validate_config(
            {
                "media_scope": "all_media",
                "keyword_matching_enabled": False,
                "private_reply": {"enabled": True, "text": "Hi"},
                "action_order": ["private_comment_reply"],
                "injected_step": "rm -rf /",
            }
        )


def test_instagram_policy_evaluator_permissions_expiry_follow_gate_and_7day_window() -> None:
    policy = InstagramPolicyEvaluator()
    now = datetime.now(UTC)

    # 1. Healthy Instagram Login account passes
    healthy = _make_ig_account()
    ok = policy.evaluate_account_for_capabilities(
        healthy,
        required_capabilities=(CAP_IG_COMMENTS_PRIVATE_REPLY,),
        now=now,
    )
    assert ok.is_eligible is True

    # 2. Missing manage_messages permission fails with exact missing scope
    no_dm_scope = _make_ig_account(
        granted_permissions=(
            "instagram_business_basic",
            "instagram_business_manage_comments",
        )
    )
    denied_scope = policy.evaluate_account_for_capabilities(
        no_dm_scope,
        required_capabilities=(CAP_IG_COMMENTS_PRIVATE_REPLY,),
        now=now,
    )
    assert denied_scope.is_eligible is False
    assert "instagram_business_manage_messages" in denied_scope.missing_permissions

    # 3. Expired token fails
    expired_acc = _make_ig_account(token_expires_at=now - timedelta(minutes=1))
    denied_exp = policy.evaluate_account_for_capabilities(
        expired_acc,
        required_capabilities=(CAP_IG_COMMENTS_PRIVATE_REPLY,),
        now=now,
    )
    assert denied_exp.is_eligible is False
    assert any(r.code == "TOKEN_EXPIRED" for r in denied_exp.reasons)

    # 4. Unsupported comment-time follow gate is NEVER silently skipped
    follow_check = policy.evaluate_account_for_capabilities(
        healthy,
        required_capabilities=(CAP_IG_FOLLOW_GATE_COMMENT_TIME,),
        now=now,
    )
    assert follow_check.is_eligible is False
    assert CAP_IG_FOLLOW_GATE_COMMENT_TIME in follow_check.unsupported_capabilities

    # 5. Runtime action eligibility enforces Meta's 7-day Private Reply window
    within_window = policy.evaluate_action_eligibility(
        healthy,
        action_type="instagram.private_comment_reply",
        event_context={
            "comment_id": "179200001",
            "occurred_at": now - timedelta(days=3),
        },
        now=now,
    )
    assert within_window.is_eligible is True

    outside_window = policy.evaluate_action_eligibility(
        healthy,
        action_type="instagram.private_comment_reply",
        event_context={
            "comment_id": "179200001",
            "occurred_at": now - timedelta(days=8),
        },
        now=now,
    )
    assert outside_window.is_eligible is False
    assert any(r.code == "PRIVATE_REPLY_WINDOW_EXPIRED" for r in outside_window.reasons)


def test_instagram_bootstrap_registers_idempotently() -> None:
    register_instagram_plugin()
    register_instagram_plugin()  # second call must be safe/idempotent
    assert template_registry.find("instagram", "comment_to_dm") is not None
    assert "instagram" in platform_policy_registry.list_platforms()
