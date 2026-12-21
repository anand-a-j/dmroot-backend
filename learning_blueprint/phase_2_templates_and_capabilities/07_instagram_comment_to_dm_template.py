"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 7
===============================================================================
WHERE TO ADD:
    app/modules/instagram/templates/comment_to_dm.py

WHAT THIS CODE DOES:
    Implements DMRoot's FIRST complete automation template:
      - `CommentToDmConfigV1`: strict Pydantic v1 configuration schema for
        Instagram Comment-to-DM (media targeting, keyword matching, public
        comment reply, private DM reply, action ordering, safe variable & URL
        validation, honest follow-CTA disclosure).
      - `InstagramCommentToDmTemplate`: compiles validated customer config into
        a `CompiledWorkflowPlan` that the shared Phase 4 engine executes!

WHY IT EXISTS:
    1. Security: `extra="forbid"` rejects unknown fields; strict URL scheme
       validation blocks `javascript:`/`data:` injection; allow-listed variable
       checks block arbitrary expression injection.
    2. Meta compliance: enforces `MAX_MESSAGE_TEXT_LENGTH` (800 chars),
       distinguishes `public_comment_reply` from `private_comment_reply`, and
       refuses fake comment-time follow verification.
    3. Reusability: Notice `compile_plan()` produces generic `CompiledStep`
       objects—the shared execution engine runs them without knowing anything
       about Instagram Comment-to-DM!
===============================================================================
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.enum.platform import Platform
from app.integrations.meta.meta_constants import MAX_MESSAGE_TEXT_LENGTH
from app.modules.automations.enums import KeywordMatchMode, StepType
from app.modules.automations.templates.base import (
    BaseAutomationTemplate,
    CompiledStep,
    CompiledWorkflowPlan,
    TemplateMetadata,
)
from app.modules.instagram.capabilities import (
    CAP_IG_COMMENTS_PRIVATE_REPLY,
    CAP_IG_COMMENTS_PUBLIC_REPLY,
    CAP_IG_COMMENTS_RECEIVE,
    CAP_IG_FOLLOW_GATE_COMMENT_TIME,
    CAP_IG_MEDIA_LIST,
)

# Strict allow-list of safe template placeholders (never Jinja/eval!).
_ALLOWED_TEMPLATE_VARIABLES = frozenset({"commenter_username"})
_VARIABLE_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")

CommentToDmActionName = Literal["public_comment_reply", "private_comment_reply"]


def _validate_safe_template_text(text: str) -> str:
    """Reject unknown {{variables}} so customers cannot inject arbitrary expressions."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Message text must not be empty")
    found = _VARIABLE_PATTERN.findall(cleaned)
    invalid = [var for var in found if var not in _ALLOWED_TEMPLATE_VARIABLES]
    if invalid:
        allowed = ", ".join(sorted(_ALLOWED_TEMPLATE_VARIABLES))
        raise ValueError(
            f"Unsupported template variable(s): {', '.join(invalid)}. "
            f"Allowed variables: {allowed}"
        )
    return cleaned


def _validate_safe_http_url(url: str | None) -> str | None:
    """Allow only absolute http:// or https:// URLs (blocks javascript:, data:, etc.)."""
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Link URL must be a valid absolute http:// or https:// URL")
    if len(cleaned) > 500:
        raise ValueError("Link URL must be at most 500 characters")
    return cleaned


class PublicCommentReplyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    replies: list[str] = Field(
        default_factory=list,
        max_length=10,
        description="1 to 10 public reply variants. If multiple are supplied, one is picked per comment.",
    )
    randomize: bool = True
    max_replies_per_user_per_media: int | None = Field(
        default=1,
        ge=1,
        le=10,
        description="Prevents replying publicly multiple times to the same user on the same post.",
    )

    @field_validator("replies")
    @classmethod
    def validate_replies(cls, items: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in items:
            text = _validate_safe_template_text(raw)
            if len(text) > 300:
                raise ValueError("Each public comment reply must be <= 300 characters")
            cleaned.append(text)
        return cleaned

    @model_validator(mode="after")
    def validate_enabled_has_replies(self) -> "PublicCommentReplyConfig":
        if self.enabled and not self.replies:
            raise ValueError(
                "At least one reply message is required when public_reply is enabled"
            )
        return self


class PrivateCommentReplyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    text: str = Field(
        default="",
        max_length=MAX_MESSAGE_TEXT_LENGTH,
        description="Private DM reply sent via Meta Private Replies (max 800 chars).",
    )
    optional_link_url: str | None = Field(
        default=None,
        description="Optional HTTPS link appended cleanly to the private reply text.",
    )
    follow_cta_text: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Optional unverified call-to-action asking the user to follow your account. "
            "Instagram cannot verify follow status on initial comment replies."
        ),
    )
    follow_cta_unverified_acknowledged: bool = Field(
        default=False,
        description="Must be true when follow_cta_text is set, confirming no automated follow check occurs.",
    )

    @field_validator("optional_link_url")
    @classmethod
    def validate_link(cls, value: str | None) -> str | None:
        return _validate_safe_http_url(value)

    @model_validator(mode="after")
    def validate_private_reply(self) -> "PrivateCommentReplyConfig":
        if self.enabled:
            self.text = _validate_safe_template_text(self.text)
            if self.follow_cta_text and not self.follow_cta_unverified_acknowledged:
                raise ValueError(
                    "follow_cta_unverified_acknowledged must be true when follow_cta_text is provided "
                    "(Instagram API cannot verify follower status on comment-time private replies)"
                )
            # Ensure combined rendered message fits Meta's text length limit!
            combined_parts = [self.text]
            if self.follow_cta_text:
                combined_parts.append(self.follow_cta_text.strip())
            if self.optional_link_url:
                combined_parts.append(self.optional_link_url)
            if len("\n\n".join(combined_parts)) > MAX_MESSAGE_TEXT_LENGTH:
                raise ValueError(
                    f"Combined private reply text, CTA, and link exceeds {MAX_MESSAGE_TEXT_LENGTH} characters"
                )
        return self


class CommentToDmConfigV1(BaseModel):
    """Customer-facing validated configuration for Instagram Comment-to-DM (v1)."""

    model_config = ConfigDict(extra="forbid")

    # Trigger & media targeting
    media_scope: Literal["all_media", "specific_media"] = "specific_media"
    media_ids: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Target Instagram media IDs (required when media_scope = 'specific_media').",
    )
    include_comment_replies: bool = Field(
        default=False,
        description="Whether replies to existing comments (parent_id set) should trigger this automation.",
    )

    # Keyword matching
    keyword_matching_enabled: bool = True
    keywords: list[str] = Field(
        default_factory=list,
        max_length=50,
        description="Keywords to match against incoming comments.",
    )
    match_mode: KeywordMatchMode = KeywordMatchMode.CONTAINS
    case_sensitive: bool = False
    normalize_text: bool = True

    # Configurable actions
    public_reply: PublicCommentReplyConfig = Field(
        default_factory=PublicCommentReplyConfig
    )
    private_reply: PrivateCommentReplyConfig = Field(
        default_factory=lambda: PrivateCommentReplyConfig(
            enabled=True,
            text="Thanks for commenting! Here are the details you requested.",
        )
    )

    # Configurable execution ordering & resilience
    action_order: list[CommentToDmActionName] = Field(
        default_factory=lambda: ["private_comment_reply"]
    )
    continue_on_public_reply_failure: bool = True

    @field_validator("media_ids")
    @classmethod
    def clean_media_ids(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v and v.strip()]
        # Preserve order while removing duplicates.
        return list(dict.fromkeys(cleaned))

    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in values:
            kw = raw.strip()
            if not kw:
                continue
            if len(kw) > 100:
                raise ValueError("Each keyword must be <= 100 characters")
            cleaned.append(kw)
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def validate_cross_field_rules(self) -> "CommentToDmConfigV1":
        if self.media_scope == "specific_media" and not self.media_ids:
            raise ValueError(
                "At least one media_id is required when media_scope is 'specific_media'"
            )
        if self.media_scope == "all_media" and self.media_ids:
            raise ValueError("media_ids must be empty when media_scope is 'all_media'")

        if self.keyword_matching_enabled and not self.keywords:
            raise ValueError(
                "At least one keyword is required when keyword_matching_enabled is true"
            )

        enabled_actions: list[CommentToDmActionName] = []
        if self.public_reply.enabled:
            enabled_actions.append("public_comment_reply")
        if self.private_reply.enabled:
            enabled_actions.append("private_comment_reply")

        if not enabled_actions:
            raise ValueError(
                "At least one action (public_reply or private_reply) must be enabled"
            )

        if len(set(self.action_order)) != len(self.action_order):
            raise ValueError("action_order must not contain duplicate actions")

        if set(self.action_order) != set(enabled_actions):
            raise ValueError(
                f"action_order must contain exactly the enabled actions: {enabled_actions}"
            )

        return self


class InstagramCommentToDmTemplate(BaseAutomationTemplate):
    metadata = TemplateMetadata(
        platform=Platform.INSTAGRAM.value,
        slug="comment_to_dm",
        name="Comment to DM",
        description=(
            "Automatically reply to Instagram post or reel comments with a configurable "
            "public comment reply and/or a Meta-compliant Private Reply DM."
        ),
        category="lead_generation",
        icon="message-circle",
        version=1,
        schema_version=1,
        trigger_type="instagram.comment.created",
        supported_conditions=(
            "media_scope",
            "comment_reply_filter",
            "keyword_match",
        ),
        supported_actions=(
            "instagram.public_comment_reply",
            "instagram.private_comment_reply",
        ),
        required_capabilities=(CAP_IG_COMMENTS_RECEIVE,),
        optional_capabilities=(
            CAP_IG_COMMENTS_PUBLIC_REPLY,
            CAP_IG_COMMENTS_PRIVATE_REPLY,
            CAP_IG_MEDIA_LIST,
        ),
        unsupported_capabilities=(CAP_IG_FOLLOW_GATE_COMMENT_TIME,),
    )
    config_model = CommentToDmConfigV1

    def required_capabilities_for_config(
        self,
        config: BaseModel,
    ) -> tuple[str, ...]:
        assert isinstance(config, CommentToDmConfigV1)
        caps: list[str] = [CAP_IG_COMMENTS_RECEIVE]
        if config.public_reply.enabled:
            caps.append(CAP_IG_COMMENTS_PUBLIC_REPLY)
        if config.private_reply.enabled:
            caps.append(CAP_IG_COMMENTS_PRIVATE_REPLY)
        return tuple(caps)

    def compile_plan(self, config: BaseModel) -> CompiledWorkflowPlan:
        """
        Compile customer config into a clean, ordered step list executed by
        the platform-agnostic Phase 4 engine.
        """
        assert isinstance(config, CommentToDmConfigV1)
        steps: list[CompiledStep] = []
        order = 0

        # Step 1: Media scope filter (only needed when targeting specific posts/reels)
        if config.media_scope == "specific_media":
            steps.append(
                CompiledStep(
                    step_id="media_scope_check",
                    step_type=StepType.CONDITION,
                    step_order=order,
                    condition_type="media_scope",
                    config={"media_ids": list(config.media_ids)},
                    on_false="end",
                )
            )
            order += 1

        # Step 2: Top-level vs reply-to-comment filter
        if not config.include_comment_replies:
            steps.append(
                CompiledStep(
                    step_id="comment_reply_filter",
                    step_type=StepType.CONDITION,
                    step_order=order,
                    condition_type="exclude_comment_replies",
                    config={},
                    on_false="end",
                )
            )
            order += 1

        # Step 3: Keyword match condition (when enabled)
        if config.keyword_matching_enabled:
            steps.append(
                CompiledStep(
                    step_id="keyword_check",
                    step_type=StepType.CONDITION,
                    step_order=order,
                    condition_type="keyword_match",
                    config={
                        "keywords": list(config.keywords),
                        "match_mode": config.match_mode.value,
                        "case_sensitive": config.case_sensitive,
                        "normalize_text": config.normalize_text,
                    },
                    on_false="end",
                )
            )
            order += 1

        # Step 4+: Actions in customer's chosen order!
        for action_name in config.action_order:
            if action_name == "public_comment_reply":
                steps.append(
                    CompiledStep(
                        step_id="public_comment_reply",
                        step_type=StepType.ACTION,
                        step_order=order,
                        action_type="instagram.public_comment_reply",
                        config={
                            "replies": list(config.public_reply.replies),
                            "randomize": config.public_reply.randomize,
                            "max_replies_per_user_per_media": (
                                config.public_reply.max_replies_per_user_per_media
                            ),
                        },
                        continue_on_error=config.continue_on_public_reply_failure,
                        max_retries=2,
                    )
                )
            elif action_name == "private_comment_reply":
                steps.append(
                    CompiledStep(
                        step_id="private_comment_reply",
                        step_type=StepType.ACTION,
                        step_order=order,
                        action_type="instagram.private_comment_reply",
                        config={
                            "text": config.private_reply.text,
                            "optional_link_url": config.private_reply.optional_link_url,
                            "follow_cta_text": config.private_reply.follow_cta_text,
                        },
                        continue_on_error=False,
                        max_retries=1,
                    )
                )
            order += 1

        return CompiledWorkflowPlan(
            platform=self.metadata.platform,
            template_slug=self.metadata.slug,
            schema_version=self.metadata.schema_version,
            trigger_type=self.metadata.trigger_type,
            steps=tuple(steps),
        )
