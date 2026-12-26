"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 9 (VERIFICATION UNIT TESTS)
===============================================================================
WHERE TO ADD:
    tests/unit/test_execution_engine_conditions_and_runner.py

WHAT THIS CODE DOES:
    Pure unit tests proving:
      1. Keyword matching edge cases (exact, contains, whole_word, punctuation,
         case sensitivity, emojis, empty comments, multiple keywords, non-matching
         substrings like 'priceless' vs 'price').
      2. Reusable AND / OR `condition_group` evaluation.
      3. `media_scope` and `exclude_comment_replies` conditions.
===============================================================================
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from app.integrations.events import InboundEvent
from app.modules.automations.capabilities import AccountCapabilityContext
from app.modules.automations.engine.conditions import (
    condition_registry,
    match_keyword,
)
from app.modules.automations.engine.triggers import TriggerContext
from app.modules.automations.enums import KeywordMatchMode


def _make_ctx(
    *,
    text: str | None = "Can you send PRICE?",
    media_id: str | None = "media_123",
    parent_id: str | None = None,
) -> TriggerContext:
    org_id = uuid4()
    acc_id = uuid4()
    event = InboundEvent(
        platform="instagram",
        event_type="instagram.comment.created",
        org_id=org_id,
        connected_account_id=acc_id,
        webhook_event_id=uuid4(),
        external_account_id="1784140000",
        external_event_id="179200001",
        sender_id="1784149999",
        media_id=media_id,
        parent_id=parent_id,
        occurred_at=datetime.now(UTC),
        text=text,
        sender_username="alice",
    )
    account = AccountCapabilityContext(
        account_id=acc_id,
        org_id=org_id,
        platform="instagram",
        platform_account_id="1784140000",
        status="active",
        auth_flow="instagram_login",
        token_type="instagram_user",
        token_expires_at=None,
        granted_permissions=("instagram_business_basic",),
        webhook_subscribed_at=datetime.now(UTC),
    )
    return TriggerContext(event=event, account=account)


def test_keyword_matching_modes_and_edge_cases() -> None:
    # Exact match ignores trailing punctuation when normalize_text=True
    assert (
        match_keyword(
            raw_text="  price!!! ",
            keywords=["PRICE"],
            match_mode=KeywordMatchMode.EXACT,
        )
        == "PRICE"
    )
    assert (
        match_keyword(
            raw_text="Send me price please",
            keywords=["PRICE"],
            match_mode=KeywordMatchMode.EXACT,
        )
        is None
    )

    # Whole-word matches "PRICE?" but NOT "priceless"
    assert (
        match_keyword(
            raw_text="What is the PRICE?",
            keywords=["price"],
            match_mode=KeywordMatchMode.WHOLE_WORD,
        )
        == "price"
    )
    assert (
        match_keyword(
            raw_text="That video is priceless!",
            keywords=["price"],
            match_mode=KeywordMatchMode.WHOLE_WORD,
        )
        is None
    )

    # Emoji-only comment works
    assert (
        match_keyword(
            raw_text="🔥🔥",
            keywords=["🔥"],
            match_mode=KeywordMatchMode.CONTAINS,
        )
        == "🔥"
    )

    # Case-sensitive toggle respected
    assert (
        match_keyword(
            raw_text="price",
            keywords=["PRICE"],
            match_mode=KeywordMatchMode.EXACT,
            case_sensitive=True,
        )
        is None
    )

    # Empty / None text returns None safely
    assert (
        match_keyword(
            raw_text="   ",
            keywords=["PRICE"],
            match_mode=KeywordMatchMode.CONTAINS,
        )
        is None
    )
    assert (
        match_keyword(
            raw_text=None,
            keywords=["PRICE"],
            match_mode=KeywordMatchMode.CONTAINS,
        )
        is None
    )


def test_condition_registry_media_reply_and_and_or_groups() -> None:
    media_cond = condition_registry.get("media_scope")
    reply_cond = condition_registry.get("exclude_comment_replies")
    group_cond = condition_registry.get("condition_group")

    ctx = _make_ctx(text="Send link please", media_id="m1", parent_id=None)
    assert media_cond.evaluate(ctx, {"media_ids": ["m1", "m2"]}).matched is True
    assert media_cond.evaluate(ctx, {"media_ids": ["m9"]}).matched is False
    assert reply_cond.evaluate(ctx, {}).matched is True

    # Missing media_id fails closed cleanly
    missing_media_ctx = _make_ctx(media_id=None)
    missing_res = media_cond.evaluate(missing_media_ctx, {"media_ids": ["m1"]})
    assert missing_res.matched is False
    assert missing_res.reason == "MISSING_MEDIA_CONTEXT"

    # Reply-to-comment rejected when exclude_comment_replies runs
    reply_ctx = _make_ctx(parent_id="parent_99")
    assert reply_cond.evaluate(reply_ctx, {}).matched is False

    # AND group passes only when both conditions pass
    and_res = group_cond.evaluate(
        ctx,
        {
            "operator": "AND",
            "conditions": [
                {"type": "media_scope", "config": {"media_ids": ["m1"]}},
                {
                    "type": "keyword_match",
                    "config": {"keywords": ["link"], "match_mode": "whole_word"},
                },
            ],
        },
    )
    assert and_res.matched is True

    # OR group passes if at least one matches
    or_res = group_cond.evaluate(
        ctx,
        {
            "operator": "OR",
            "conditions": [
                {"type": "media_scope", "config": {"media_ids": ["other"]}},
                {
                    "type": "keyword_match",
                    "config": {"keywords": ["link"], "match_mode": "contains"},
                },
            ],
        },
    )
    assert or_res.matched is True
