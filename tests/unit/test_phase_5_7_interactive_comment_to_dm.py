"""
Unit test suite for Phase 5.7 Interactive Comment-to-DM v2:
  - CommentToDmConfigV2 validation & Meta hard limits (20-char button, 23h delay, Opening DM gate)
  - Backward-compatible v1 -> v2 upgrade & Visual Builder preview payload
  - Media picker display_type & caption_preview helpers
  - Signed Postback tokens (roundtrip + tamper rejection)
  - Webhook parser (`postback`, `quick_reply`, `message`, echo/self ignore)
  - Bot-click filter (`HEAD`, `facebookexternalhit`, real Instagram mobile browser)
  - Email extraction & opt-out detection
  - Meta Error 230 mapping & runtime 7d / 24h / consent policy gates
  - FollowCheckCondition (`True`, `False`, Error 230 `proceed_anyway` vs `stop_with_message`)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from app.core.exceptions import BadRequestException
from app.integrations.events import InboundEvent
from app.integrations.instagram.client import InstagramButton, InstagramUserProfile
from app.integrations.instagram.webhook_parser import (
    split_instagram_payload,
    to_inbound_event,
)
from app.integrations.meta.errors import (
    MetaInvalidRequestError,
    MetaUserConsentRequiredError,
    MetaWindowClosedError,
    build_error,
)
from app.modules.automations.capabilities import (
    AccountCapabilityContext,
    platform_policy_registry,
)
from app.modules.automations.engine.conditions import (
    extract_valid_email,
    is_opt_out_reply,
)
from app.modules.automations.engine.executor import (
    build_postback_token,
    verify_postback_token,
)
from app.modules.automations.engine.triggers import TriggerContext
from app.modules.automations.redirect_router import is_preview_bot_request
from app.modules.instagram.conditions.follow_check import FollowCheckCondition
from app.modules.instagram.media_service import (
    _build_caption_preview,
    _resolve_display_type,
)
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


def test_v2_config_validates_and_compiles_approved_before_link_flow() -> None:
    tpl = InstagramCommentToDmTemplate()
    validated = tpl.validate_config(_full_v2_config(), schema_version=2)
    assert isinstance(validated, CommentToDmConfigV2)
    assert validated.email_collection.position == "before_link"
    assert validated.follow_verification.on_verification_unavailable == "proceed_anyway"

    plan = tpl.compile_plan(validated)
    step_ids = [s.step_id for s in plan.steps]
    for expected_id in (
        "public_comment_reply",
        "opening_dm",
        "wait_opening_click",
        "check_follow_status",
        "send_follow_prompt_dm",
        "wait_follow_recheck",
        "send_email_prompt",
        "wait_email_reply",
        "validate_email_reply",
        "send_email_confirmation",
        "send_link_dm",
        "delay_before_followup",
        "check_link_clicked",
        "send_followup_dm",
    ):
        assert expected_id in step_ids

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

    preview = tpl.build_visual_preview(validated, sample_username="anand")
    assert preview["schema_version"] == 2
    assert len(preview["blocks"]) == 7
    assert preview["compiled_step_count"] == len(plan.steps)


def test_meta_button_20_char_limit_enforced() -> None:
    tpl = InstagramCommentToDmTemplate()
    bad = _full_v2_config()
    bad["opening_dm"]["button_text"] = "This button label is way too long for Meta"
    with pytest.raises(BadRequestException):
        tpl.validate_config(bad, schema_version=2)

    with pytest.raises(MetaInvalidRequestError):
        InstagramButton(
            type="postback",
            title="123456789012345678901",
            payload="ok",
        ).to_meta_dict()


def test_meta_24h_window_caps_followup_delay_at_23_hours() -> None:
    tpl = InstagramCommentToDmTemplate()
    bad = _full_v2_config()
    bad["followup_dm"]["delay_minutes"] = 1440  # 24h exceeds 1,380 min safe cap!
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
        "public_reply": {
            "enabled": True,
            "replies": ["Check DM!"],
            "randomize": False,
        },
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


def test_media_picker_helpers() -> None:
    assert _resolve_display_type("VIDEO", "REELS") == "reel"
    assert _resolve_display_type("CAROUSEL_ALBUM", "FEED") == "carousel"
    assert _resolve_display_type("IMAGE", "FEED") == "post"
    assert _build_caption_preview("  Hello\n   world  ") == "Hello world"
    long_caption = "A" * 200
    preview = _build_caption_preview(long_caption, max_len=20)
    assert preview is not None and len(preview) == 20 and preview.endswith("…")


def test_signed_postback_token_roundtrip_and_tamper_rejection() -> None:
    exec_id = uuid4()
    token = build_postback_token(
        execution_id=exec_id,
        step_id="wait_opening_click",
        tag="opening_cta",
    )
    assert len(token) < 200
    assert verify_postback_token(token) == (
        exec_id,
        "wait_opening_click",
        "opening_cta",
    )
    tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
    assert verify_postback_token(tampered) is None


def test_webhook_parser_parses_postback_and_messages_and_ignores_echoes() -> None:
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
                            "quick_reply": {"payload": "qr_token_1"},
                        },
                    },
                    {
                        "sender": {"id": "17841400000000001"},
                        "recipient": {"id": "999888777"},
                        "timestamp": 1735689606000,
                        "message": {
                            "mid": "m_echo_1",
                            "text": "Sent!",
                            "is_echo": True,
                        },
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

    msg_inbound = to_inbound_event(
        event_type=raw_events[1].event_type,
        external_account_id="17841400000000001",
        external_event_id="m_text_1",
        payload=raw_events[1].payload,
        org_id=uuid4(),
        connected_account_id=uuid4(),
        webhook_event_id=uuid4(),
    )
    assert msg_inbound is not None
    assert msg_inbound.quick_reply_payload == "qr_token_1"


def test_bot_click_filter_protects_followup_dm_from_meta_crawlers() -> None:
    assert is_preview_bot_request("HEAD", "Mozilla/5.0") is True
    assert (
        is_preview_bot_request(
            "GET",
            "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
        )
        is True
    )
    assert is_preview_bot_request("GET", "Meta-ExternalAgent/1.1") is True
    assert is_preview_bot_request("GET", "") is True
    assert (
        is_preview_bot_request(
            "GET",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/22A3354 Instagram 350.0.0.21.90",
        )
        is False
    )


def test_email_extraction_and_opt_out() -> None:
    assert (
        extract_valid_email("Sure! My email is Alice.Dev+ig@Example.com thanks!")
        == "alice.dev+ig@example.com"
    )
    assert extract_valid_email("not-an-email-at-all") is None
    assert is_opt_out_reply("Skip!") is True
    assert is_opt_out_reply("No thanks.") is True
    assert is_opt_out_reply("alice@example.com") is False


def test_meta_error_230_and_2018278_mappings() -> None:
    err230 = build_error(
        400,
        {"error": {"message": "User consent is required", "code": 230}},
        {},
    )
    assert isinstance(err230, MetaUserConsentRequiredError)

    err_window = build_error(
        400,
        {
            "error": {
                "message": "Outside allowed window",
                "code": 10,
                "error_subcode": 2018278,
            }
        },
        {},
    )
    assert isinstance(err_window, MetaWindowClosedError)


def test_meta_24h_policy_gate_enforces_consent_and_window() -> None:
    policy = InstagramPolicyEvaluator()
    acc = _sample_active_account()
    now = datetime.now(UTC)

    res_no_consent = policy.evaluate_action_eligibility(
        acc,
        action_type="instagram.send_link_dm",
        event_context={"recipient_igsid": "999888777", "last_user_interaction_at": None},
        now=now,
    )
    assert res_no_consent.is_eligible is False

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


@pytest.mark.asyncio
async def test_follow_check_condition_branches_and_error_230_fallback() -> None:
    platform_policy_registry.register(InstagramPolicyEvaluator())
    acc = _sample_active_account()
    now = datetime.now(UTC)
    event = InboundEvent(
        platform="instagram",
        event_type="instagram.comment.created",
        org_id=acc.org_id,
        connected_account_id=acc.account_id,
        webhook_event_id=uuid4(),
        external_account_id=acc.platform_account_id,
        external_event_id="comment_1",
        sender_id="igsid_999",
        occurred_at=now,
    )
    trigger_ctx = TriggerContext(event=event, account=acc)
    state = {
        "recipient_igsid": "igsid_999",
        "last_user_interaction_at": now.isoformat(),
    }

    class _FakeClient:
        def __init__(self, profile=None, exc=None):
            self._profile = profile
            self._exc = exc

        async def get_user_profile(self, *, igsid: str):
            if self._exc:
                raise self._exc
            return self._profile

    fake_token_ctx = {
        "ciphertext": "fake",
        "auth_flow": "instagram_login",
        "platform_account_id": acc.platform_account_id,
    }

    with (
        patch("app.modules.instagram.conditions.follow_check.get_pool", return_value=None),
        patch(
            "app.modules.instagram.conditions.follow_check.accounts_repo.get_token_context",
            new=AsyncMock(return_value=fake_token_ctx),
        ),
        patch(
            "app.modules.instagram.conditions.follow_check.decrypt_token",
            return_value="plain_token",
        ),
        patch(
            "app.modules.instagram.conditions.follow_check.contacts_repo.update_contact_follow_status",
            new=AsyncMock(),
        ),
    ):
        # 1. Verified following -> matched=True
        cond_true = FollowCheckCondition(
            client_factory=lambda **_: _FakeClient(
                profile=InstagramUserProfile(
                    igsid="igsid_999",
                    name="Alice",
                    username="alice",
                    is_user_follow_business=True,
                    usage_percent=5,
                )
            )
        )
        res_true = await cond_true.evaluate_async(trigger_ctx, {}, state_data=state)
        assert res_true.matched is True
        assert res_true.reason == "FOLLOW_VERIFIED"

        # 2. Verified NOT following -> matched=False (triggers Branch B!)
        cond_false = FollowCheckCondition(
            client_factory=lambda **_: _FakeClient(
                profile=InstagramUserProfile(
                    igsid="igsid_999",
                    name="Alice",
                    username="alice",
                    is_user_follow_business=False,
                    usage_percent=5,
                )
            )
        )
        res_false = await cond_false.evaluate_async(trigger_ctx, {}, state_data=state)
        assert res_false.matched is False
        assert res_false.reason == "NOT_FOLLOWING"

        # 3. Meta Error 230 with approved default `proceed_anyway` -> proceeds cleanly, never fakes True!
        cond_230 = FollowCheckCondition(
            client_factory=lambda **_: _FakeClient(
                exc=MetaUserConsentRequiredError("User consent required", code=230)
            )
        )
        res_proceed = await cond_230.evaluate_async(
            trigger_ctx,
            {"on_verification_unavailable": "proceed_anyway"},
            state_data=state,
        )
        assert res_proceed.matched is True
        assert res_proceed.reason == "FOLLOW_CHECK_UNAVAILABLE_PROCEEDED"
        assert res_proceed.state_updates["follow_verified"] is None

        # 4. Meta Error 230 with strict `stop_with_message` -> stops cleanly!
        res_stop = await cond_230.evaluate_async(
            trigger_ctx,
            {"on_verification_unavailable": "stop_with_message", "max_rechecks": 3},
            state_data=state,
        )
        assert res_stop.matched is False
        assert res_stop.reason == "FOLLOW_CHECK_UNAVAILABLE_STOPPED"
        assert res_stop.state_updates["follow_check_attempts"] == 3
