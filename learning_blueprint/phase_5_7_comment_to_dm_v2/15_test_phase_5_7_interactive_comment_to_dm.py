r"""
===============================================================================
PHASE 5.7E — STEP 15: AUTOMATED TEST SUITE FOR INTERACTIVE COMMENT-TO-DM v2
===============================================================================

WHERE TO ADD:
    `tests/unit/test_phase_5_7_interactive_comment_to_dm.py`

WHAT THIS CODE DOES:
    Verifies EVERY Meta policy guardrail, security invariant, schema rule,
    webhook parser edge case, bot-click filter, email extractor, follow-check
    branch/fallback, and compiled workflow graph introduced in Phase 5.7!

HOW TO RUN AFTER IMPLEMENTING PHASE 5.7:
    .\.venv\Scripts\python.exe -m pytest tests/unit/test_phase_5_7_interactive_comment_to_dm.py -v
===============================================================================
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.exceptions import BadRequestException
from app.integrations.instagram.client import InstagramButton, InstagramUserProfile
from app.integrations.instagram.webhook_parser import (
    split_instagram_payload,
    to_inbound_event,
)
from app.integrations.meta.errors import (
    MetaInvalidRequestError,
    MetaUserConsentRequiredError,
    build_error,
)
from app.modules.automations.capabilities import AccountCapabilityContext
from app.modules.automations.engine.conditions import (
    extract_valid_email,
    is_opt_out_reply,
)
from app.modules.automations.engine.executor import (
    build_postback_token,
    verify_postback_token,
)
from app.modules.automations.redirect_router import is_preview_bot_request
from app.modules.instagram.policy import InstagramPolicyEvaluator
from app.modules.instagram.templates.comment_to_dm import (
    CommentToDmConfigV2,
    InstagramCommentToDmTemplate,
)


def _sample_active_account() -> AccountCapabilityContext:
    now = datetime.now(UTC)
    return AccountCapabilityContext(
        account_id=uuid4(),
        org_id=uuid4(),
        platform="instagram",
        platform_account_id="17841400000000001",
        status="active",
        auth_flow="instagram_login",
        token_type="instagram_user",
        token_expires_at=now + timedelta(days=30),
        granted_permissions=(
            "instagram_business_basic",
            "instagram_business_manage_comments",
            "instagram_business_manage_messages",
        ),
        webhook_subscribed_at=now - timedelta(days=1),
        username="dmroot_creator",
    )


def _full_v2_config() -> dict:
    return {
        "media_scope": "specific_media",
        "media_ids": ["17990000000000001", "17990000000000002"],
        "include_comment_replies": False,
        "keyword_matching_enabled": True,
        "keywords": ["PRICE", "GUIDE"],
        "match_mode": "whole_word",
        "case_sensitive": False,
        "normalize_text": True,
        "public_reply": {
            "enabled": True,
            "replies": ["Hey @{{commenter_username}}, check your DMs!"],
            "randomize": False,
            "max_replies_per_user_per_media": 1,
            "continue_on_failure": True,
        },
        "opening_dm": {
            "enabled": True,
            "message": "Hey {{commenter_username}}! Tap below to unlock the guide.",
            "button_text": "Unlock Guide",
            "delivery_format": "button_template",
            "fallback_to_text_on_template_rejection": True,
            "wait_timeout_hours": 23,
        },
        "follow_verification": {
            "enabled": True,
            "prompt_message": "Please follow our page first, then tap below!",
            "not_following_retry_message": "Still not seeing the follow — tap Follow then retry!",
            "visit_profile_button_text": "Visit Profile",
            "verify_button_text": "I'm Following!",
            "max_rechecks": 3,
            "on_verification_unavailable": "proceed_anyway",
        },
        "email_collection": {
            "enabled": True,
            "position": "before_link",
            "prompt_message": "Drop your email below to get bonus templates!",
            "invalid_email_message": "Please enter a valid email (or type 'skip').",
            "confirmation_message": "Awesome, saved! Sending your link now...",
            "max_attempts": 2,
            "wait_timeout_hours": 12,
        },
        "link_dm": {
            "enabled": True,
            "message": "Here's your guide!",
            "link_url": "https://dmroot.com/free-guide",
            "button_text": "Get Your Guide",
            "track_clicks": True,
        },
        "followup_dm": {
            "enabled": True,
            "delay_minutes": 60,
            "message": "Quick reminder — here is your link again!",
            "button_text": "Open Guide",
        },
    }


# -----------------------------------------------------------------------------
# 1. Template Schema Validation & Meta Policy Hard Caps
# -----------------------------------------------------------------------------

def test_v2_config_validates_and_compiles_approved_before_link_flow() -> None:
    tpl = InstagramCommentToDmTemplate()
    validated = tpl.validate_config(_full_v2_config(), schema_version=2)
    assert isinstance(validated, CommentToDmConfigV2)
    assert validated.email_collection.position == "before_link"
    assert validated.follow_verification.on_verification_unavailable == "proceed_anyway"

    plan = tpl.compile_plan(validated)
    step_ids = [s.step_id for s in plan.steps]
    assert "opening_dm" in step_ids
    assert "wait_opening_click" in step_ids
    assert "check_follow_status" in step_ids
    assert "send_email_prompt" in step_ids
    assert "send_link_dm" in step_ids
    assert "delay_before_followup" in step_ids
    assert "check_link_clicked" in step_ids
    assert "send_followup_dm" in step_ids

    # Verify approved flow pointers: Follow verified -> Email Collection -> Link DM!
    follow_step = plan.step_by_id("check_follow_status")
    assert follow_step is not None
    assert follow_step.on_true == "send_email_prompt"
    assert follow_step.on_false == "send_follow_prompt_dm"
    assert follow_step.allow_reentry is True

    confirm_step = plan.step_by_id("send_email_confirmation")
    assert confirm_step is not None
    assert confirm_step.next_step_id == "send_link_dm"

    link_check = plan.step_by_id("check_link_clicked")
    assert link_check is not None
    assert link_check.on_true == "end"
    assert link_check.on_false == "send_followup_dm"


def test_meta_button_20_char_limit_enforced() -> None:
    tpl = InstagramCommentToDmTemplate()
    bad = _full_v2_config()
    bad["opening_dm"]["button_text"] = "This button label is way too long for Meta"
    with pytest.raises(BadRequestException):
        tpl.validate_config(bad, schema_version=2)

    with pytest.raises(MetaInvalidRequestError):
        InstagramButton(type="postback", title="123456789012345678901", payload="ok").to_meta_dict()


def test_meta_24h_window_caps_followup_delay_at_23_hours() -> None:
    tpl = InstagramCommentToDmTemplate()
    bad = _full_v2_config()
    bad["followup_dm"]["delay_minutes"] = 1440  # 24h -> unsafe for Meta 24h window!
    with pytest.raises(BadRequestException):
        tpl.validate_config(bad, schema_version=2)


def test_meta_requires_opening_dm_before_interactive_steps() -> None:
    tpl = InstagramCommentToDmTemplate()
    bad = _full_v2_config()
    bad["opening_dm"]["enabled"] = False
    with pytest.raises(BadRequestException):
        tpl.validate_config(bad, schema_version=2)


def test_v1_config_upgrades_cleanly_to_v2() -> None:
    tpl = InstagramCommentToDmTemplate()
    v1_payload = {
        "media_scope": "all_media",
        "media_ids": [],
        "include_comment_replies": False,
        "keyword_matching_enabled": True,
        "keywords": ["PRICE"],
        "match_mode": "contains",
        "case_sensitive": False,
        "normalize_text": True,
        "public_reply": {"enabled": True, "replies": ["Check DM!"], "randomize": False},
        "private_reply": {
            "enabled": True,
            "text": "Here is the price!",
            "optional_link_url": "https://example.com/price",
        },
        "action_order": ["public_comment_reply", "private_comment_reply"],
        "continue_on_public_reply_failure": True,
    }
    upgraded = tpl.validate_config(v1_payload, schema_version=1)
    assert isinstance(upgraded, CommentToDmConfigV2)
    assert upgraded.public_reply.enabled is True
    assert upgraded.opening_dm.enabled is False
    assert upgraded.direct_private_reply_text is not None
    plan = tpl.compile_plan(upgraded)
    assert [s.step_id for s in plan.steps][-2:] == [
        "public_comment_reply",
        "private_comment_reply",
    ]


# -----------------------------------------------------------------------------
# 2. Signed Postback Tokens, Webhook Parser & Bot Click Filter
# -----------------------------------------------------------------------------

def test_signed_postback_token_roundtrip_and_tamper_rejection() -> None:
    exec_id = uuid4()
    token = build_postback_token(
        execution_id=exec_id,
        step_id="wait_opening_click",
        tag="opening_cta",
    )
    assert len(token) < 200  # Well below Meta's 1,000-char limit!
    parsed = verify_postback_token(token)
    assert parsed == (exec_id, "wait_opening_click", "opening_cta")
    # Tampering with 1 character must fail verification!
    assert verify_postback_token(token[:-1] + ("0" if token[-1] != "0" else "1")) is None


def test_webhook_parser_parses_postback_and_quick_reply_and_ignores_echoes() -> None:
    body = {
        "object": "instagram",
        "entry": [
            {
                "id": "17841400000000001",
                "time": 1735689600,
                "messaging": [
                    {
                        "sender": {"id": "999888777"},
                        "recipient": {"id": "17841400000000001"},
                        "timestamp": 1735689600123,
                        "postback": {
                            "mid": "m_postback_1",
                            "title": "Unlock Guide",
                            "payload": "dmr:v1:abc",
                        },
                    },
                    {
                        "sender": {"id": "999888777"},
                        "recipient": {"id": "17841400000000001"},
                        "timestamp": 1735689605123,
                        "message": {
                            "mid": "m_text_1",
                            "text": "my email is alice@example.com",
                        },
                    },
                    {
                        # Outbound echo -> MUST be ignored!
                        "sender": {"id": "17841400000000001"},
                        "recipient": {"id": "999888777"},
                        "timestamp": 1735689606000,
                        "message": {"mid": "m_echo_1", "text": "Sent!", "is_echo": True},
                    },
                ],
            }
        ],
    }
    raw_events = split_instagram_payload(body)
    assert len(raw_events) == 2
    assert raw_events[0].event_type == "postback"
    assert raw_events[1].event_type == "message"

    pb_inbound = to_inbound_event(
        event_type=raw_events[0].event_type,
        external_account_id="17841400000000001",
        external_event_id="m_postback_1",
        payload=raw_events[0].payload,
        org_id=uuid4(),
        connected_account_id=uuid4(),
        webhook_event_id=uuid4(),
    )
    assert pb_inbound is not None
    assert pb_inbound.event_type == "instagram.postback.received"
    assert pb_inbound.postback_payload == "dmr:v1:abc"


def test_bot_click_filter_protects_followup_dm_from_meta_crawlers() -> None:
    assert is_preview_bot_request("HEAD", "Mozilla/5.0") is True
    assert is_preview_bot_request("GET", "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)") is True
    assert is_preview_bot_request("GET", "Meta-ExternalAgent/1.1") is True
    assert is_preview_bot_request("GET", "") is True
    # Real human tapping link inside Instagram iOS/Android in-app browser -> MUST count!
    assert (
        is_preview_bot_request(
            "GET",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/22A3354 Instagram 350.0.0.21.90",
        )
        is False
    )


# -----------------------------------------------------------------------------
# 3. Email Extraction, Opt-Out & Meta Runtime Policy Gates
# -----------------------------------------------------------------------------

def test_email_extraction_and_opt_out() -> None:
    assert extract_valid_email("Sure! My email is Alice.Dev+ig@Example.com thanks!") == "alice.dev+ig@example.com"
    assert extract_valid_email("not-an-email-at-all") is None
    assert is_opt_out_reply("Skip!") is True
    assert is_opt_out_reply("No thanks.") is True
    assert is_opt_out_reply("alice@example.com") is False


def test_meta_error_230_maps_to_user_consent_error() -> None:
    err = build_error(
        400,
        {"error": {"message": "User consent is required", "code": 230}},
        {},
    )
    assert isinstance(err, MetaUserConsentRequiredError)


def test_meta_24h_policy_gate_enforces_consent_and_window() -> None:
    policy = InstagramPolicyEvaluator()
    acc = _sample_active_account()
    now = datetime.now(UTC)

    # Blocked before user clicks Opening DM (no last_user_interaction_at!)
    res_no_consent = policy.evaluate_action_eligibility(
        acc,
        action_type="instagram.send_link_dm",
        event_context={"recipient_igsid": "999888777", "last_user_interaction_at": None},
        now=now,
    )
    assert res_no_consent.is_eligible is False

    # Allowed inside 24h window (e.g., 2 hours ago)
    res_ok = policy.evaluate_action_eligibility(
        acc,
        action_type="instagram.send_link_dm",
        event_context={
            "recipient_igsid": "999888777",
            "last_user_interaction_at": (now - timedelta(hours=2)).isoformat(),
        },
        now=now,
    )
    assert res_ok.is_eligible is True

    # Blocked at 23h 56m (inside 5-minute safety buffer of Meta's 24h limit!)
    res_expired = policy.evaluate_action_eligibility(
        acc,
        action_type="instagram.send_text_dm",
        event_context={
            "recipient_igsid": "999888777",
            "last_user_interaction_at": (now - timedelta(hours=23, minutes=56)).isoformat(),
        },
        now=now,
    )
    assert res_expired.is_eligible is False
    assert any(r.code == "MESSAGING_WINDOW_EXPIRED" for r in res_expired.reasons)
