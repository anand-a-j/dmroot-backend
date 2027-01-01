"""
===============================================================================
PHASE 5.7D — STEP 14: COMMENT-TO-DM v2 TEMPLATE, PREVIEW API & FINAL WIRING
===============================================================================

WHERE TO UPDATE:
    1. `app/modules/instagram/templates/comment_to_dm.py`  (Part 1 — Full v2 Template + v1->v2 Upgrader + Visual Preview!)
    2. `app/modules/automations/service.py` & `router.py`  (Part 2 — `POST /api/v1/automations/preview` + `GET /api/v1/automations/{id}/leads`)
    3. `app/modules/instagram/bootstrap.py`                (Part 3 — Register v2 triggers, conditions, actions)
    4. `app/main.py` & `app/api/v1/router.py`              (Part 4 — Mount `/r/{short_code}` + `/api/v1/contacts`)

ALL 6 USER-APPROVED DECISIONS LOCKED IN HERE:
    1. Opening DM: Button Template default (`<= 20` char CTA title) + safe automatic fallback.
    2. Email Collection: Optional step, default `position = "before_link"` (also supports `"after_link"` / `"after_followup"`).
    3. Follow Verification Unavailable Fallback: default `"proceed_anyway"` (also supports `"stop_with_message"`), max rechecks `1..5` (default 3).
    4. Follow-up DM Delay Cap: strictly `1..1,380` minutes (`<= 23` hours inside Meta's 24h window!).
    5. Billing Metering: 1 `ig.dm_sent` per outbound DM sent (via `execute_metered_instagram_dm`).
    6. Public Comment Reply: KEPT as optional toggle in v2, plus automatic `upgrade_config(from_version=1)` so zero v1 automations ever break!

WHY IT EXISTS:
    Compiles the customer's visual builder settings into a strict, cycle-safe,
    Meta-compliant `CompiledWorkflowPlan` AND produces live message previews +
    visual node/edge graphs BEFORE saving or activating!
===============================================================================
"""

from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.enum.platform import Platform
from app.integrations.meta import meta_constants as c
from app.modules.automations.enums import KeywordMatchMode, StepType
from app.modules.automations.templates.base import (
    BaseAutomationTemplate,
    CompiledStep,
    CompiledWorkflowPlan,
    TemplateMetadata,
)
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import (
    CAP_IG_COMMENTS_PRIVATE_REPLY,
    CAP_IG_COMMENTS_PUBLIC_REPLY,
    CAP_IG_COMMENTS_RECEIVE,
    CAP_IG_DM_SEND,
    CAP_IG_FOLLOW_GATE_COMMENT_TIME,
    CAP_IG_FOLLOW_GATE_CONSENTED_DM,
    CAP_IG_INTERACTIVE_TEMPLATES,
    CAP_IG_MEDIA_LIST,
)

_MAX_BTN_LEN = getattr(c, "MAX_BUTTON_TITLE_LENGTH", 20)
_MAX_DELAY_MINUTES = getattr(c, "MAX_FOLLOWUP_DELAY_MINUTES", 23 * 60)  # 1,380 min
_MAX_MSG_LEN = c.MAX_MESSAGE_TEXT_LENGTH

_ALLOWED_TEMPLATE_VARIABLES = frozenset({"commenter_username"})
_VARIABLE_PATTERN = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")


def _validate_safe_text(text: str, *, max_len: int = _MAX_MSG_LEN) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Message text must not be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"Message text must be <= {max_len} characters")
    found = _VARIABLE_PATTERN.findall(cleaned)
    invalid = [var for var in found if var not in _ALLOWED_TEMPLATE_VARIABLES]
    if invalid:
        allowed = ", ".join(sorted(_ALLOWED_TEMPLATE_VARIABLES))
        raise ValueError(
            f"Unsupported template variable(s): {', '.join(invalid)}. "
            f"Allowed variables: {allowed}"
        )
    return cleaned


def _validate_button_title(title: str) -> str:
    cleaned = title.strip()
    if not cleaned:
        raise ValueError("Button text must not be empty")
    if len(cleaned) > _MAX_BTN_LEN:
        raise ValueError(
            f"Button text must be <= {_MAX_BTN_LEN} characters (Meta Instagram limit)"
        )
    return cleaned


def _validate_http_url(url: str) -> str:
    cleaned = url.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Link URL must be a valid absolute http:// or https:// URL")
    if len(cleaned) > 500:
        raise ValueError("Link URL must be at most 500 characters")
    return cleaned


# =============================================================================
# PART 1 — `CommentToDmConfigV2` PYDANTIC BLOCKS (`comment_to_dm.py`)
# =============================================================================

class PublicCommentReplyConfigV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    replies: list[str] = Field(default_factory=list, max_length=10)
    randomize: bool = True
    max_replies_per_user_per_media: int | None = Field(default=1, ge=1, le=10)
    continue_on_failure: bool = True

    @field_validator("replies")
    @classmethod
    def validate_replies(cls, items: list[str]) -> list[str]:
        return [_validate_safe_text(raw, max_len=300) for raw in items]

    @model_validator(mode="after")
    def validate_enabled(self) -> PublicCommentReplyConfigV2:
        if self.enabled and not self.replies:
            raise ValueError("At least one reply is required when public_reply is enabled")
        return self


class OpeningDmConfig(BaseModel):
    """Interactive Opening DM that invites the commenter into a 2-way conversation."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    message: str = Field(
        default="Hey {{commenter_username}}! Tap the button below and I'll send you the link right away.",
        max_length=_MAX_MSG_LEN,
    )
    button_text: str = Field(
        default="Send me the link",
        max_length=_MAX_BTN_LEN,
        description="Meta Button Template CTA title (max 20 chars).",
    )
    delivery_format: Literal["button_template", "quick_reply", "text_prompt"] = (
        "button_template"
    )
    fallback_to_text_on_template_rejection: bool = True
    wait_timeout_hours: int = Field(
        default=23,
        ge=1,
        le=23,
        description="Hours to wait for user click before cleanly expiring execution.",
    )

    @model_validator(mode="after")
    def validate_fields(self) -> OpeningDmConfig:
        if self.enabled:
            self.message = _validate_safe_text(self.message)
            self.button_text = _validate_button_title(self.button_text)
        return self


class FollowVerificationConfig(BaseModel):
    """Consented Instagram Follow Verification (runs ONLY after Opening DM click!)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    prompt_message: str = Field(
        default="Quick step before I send it — please follow our account, then tap 'I'm Following!' below.",
        max_length=_MAX_MSG_LEN,
    )
    not_following_retry_message: str = Field(
        default="Hmm, I don't see the follow yet! Make sure you've tapped Follow on our profile, then tap below to check again.",
        max_length=_MAX_MSG_LEN,
    )
    visit_profile_button_text: str = Field(default="Visit Profile", max_length=_MAX_BTN_LEN)
    verify_button_text: str = Field(default="I'm Following!", max_length=_MAX_BTN_LEN)
    max_rechecks: int = Field(
        default=3,
        ge=1,
        le=5,
        description="Anti-infinite-loop cap on follow re-verification attempts.",
    )
    max_rechecks_exceeded_message: str = Field(
        default="Looks like we couldn't verify your follow right now. Follow our page anytime and comment again to get the link!",
        max_length=_MAX_MSG_LEN,
    )
    on_verification_unavailable: Literal["proceed_anyway", "stop_with_message"] = (
        "proceed_anyway"
    )

    @model_validator(mode="after")
    def validate_fields(self) -> FollowVerificationConfig:
        if self.enabled:
            self.prompt_message = _validate_safe_text(self.prompt_message)
            self.not_following_retry_message = _validate_safe_text(
                self.not_following_retry_message
            )
            self.max_rechecks_exceeded_message = _validate_safe_text(
                self.max_rechecks_exceeded_message
            )
            self.visit_profile_button_text = _validate_button_title(
                self.visit_profile_button_text
            )
            self.verify_button_text = _validate_button_title(self.verify_button_text)
        return self


class EmailCollectionConfig(BaseModel):
    """Optional Email Collection via DM reply (default position: `before_link`!)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    position: Literal["before_link", "after_link", "after_followup"] = "before_link"
    prompt_message: str = Field(
        default="Would you like me to send you more useful resources? Drop your email address below!",
        max_length=_MAX_MSG_LEN,
    )
    invalid_email_message: str = Field(
        default="That doesn't look like a valid email address — could you type it again? (Or reply 'skip' to continue.)",
        max_length=_MAX_MSG_LEN,
    )
    confirmation_message: str = Field(
        default="Got it, thank you! You're all set.",
        max_length=_MAX_MSG_LEN,
    )
    max_attempts: int = Field(default=2, ge=1, le=3)
    wait_timeout_hours: int = Field(default=12, ge=1, le=22)

    @model_validator(mode="after")
    def validate_fields(self) -> EmailCollectionConfig:
        if self.enabled:
            self.prompt_message = _validate_safe_text(self.prompt_message)
            self.invalid_email_message = _validate_safe_text(self.invalid_email_message)
            self.confirmation_message = _validate_safe_text(self.confirmation_message)
        return self


class LinkDmConfig(BaseModel):
    """Main resource delivery DM with configurable message, HTTPS link & CTA button."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    message: str = Field(
        default="Hey {{commenter_username}}! Thanks for commenting. Here's the resource I promised you!",
        max_length=_MAX_MSG_LEN,
    )
    link_url: str | None = Field(default=None)
    button_text: str = Field(default="Get Your Resource", max_length=_MAX_BTN_LEN)
    track_clicks: bool = True

    @model_validator(mode="after")
    def validate_fields(self) -> LinkDmConfig:
        if self.enabled:
            self.message = _validate_safe_text(self.message)
            self.button_text = _validate_button_title(self.button_text)
            if not self.link_url:
                raise ValueError("link_url is required when link_dm is enabled")
            self.link_url = _validate_http_url(self.link_url)
        return self


class FollowupDmConfig(BaseModel):
    """Conditional reminder DM sent ONLY if the recipient didn't click the link!"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    delay_minutes: int = Field(
        default=60,
        ge=1,
        le=_MAX_DELAY_MINUTES,  # Strictly <= 1,380 min (23h) inside Meta's 24h window!
        description="Minutes to wait before checking link click (max 1,380 = 23 hours per Meta 24h policy).",
    )
    message: str = Field(
        default="Hey! Just checking in — you requested this resource earlier. Here's the link again in case you missed it!",
        max_length=_MAX_MSG_LEN,
    )
    button_text: str = Field(default="Get Your Resource", max_length=_MAX_BTN_LEN)

    @model_validator(mode="after")
    def validate_fields(self) -> FollowupDmConfig:
        if self.enabled:
            self.message = _validate_safe_text(self.message)
            self.button_text = _validate_button_title(self.button_text)
        return self


class CommentToDmConfigV2(BaseModel):
    """Complete interactive Comment-to-DM workflow configuration (schema_version = 2)."""

    model_config = ConfigDict(extra="forbid")

    # Step 1: Media targeting (supports 1 or multi-select posts/reels, or all media)
    media_scope: Literal["all_media", "specific_media"] = "specific_media"
    media_ids: list[str] = Field(default_factory=list, max_length=50)
    include_comment_replies: bool = False

    # Step 2: Keyword matching (100% UNCHANGED logic!)
    keyword_matching_enabled: bool = True
    keywords: list[str] = Field(default_factory=list, max_length=50)
    match_mode: KeywordMatchMode = KeywordMatchMode.CONTAINS
    case_sensitive: bool = False
    normalize_text: bool = True

    # Optional Public Comment Reply (Decision 6: kept for backward compatibility!)
    public_reply: PublicCommentReplyConfigV2 = Field(
        default_factory=PublicCommentReplyConfigV2
    )

    # Interactive DM Conversation Blocks
    opening_dm: OpeningDmConfig = Field(default_factory=OpeningDmConfig)
    follow_verification: FollowVerificationConfig = Field(
        default_factory=FollowVerificationConfig
    )
    email_collection: EmailCollectionConfig = Field(
        default_factory=EmailCollectionConfig
    )
    link_dm: LinkDmConfig = Field(
        default_factory=lambda: LinkDmConfig(
            enabled=True,
            link_url="https://example.com",
        )
    )
    followup_dm: FollowupDmConfig = Field(default_factory=FollowupDmConfig)

    # Legacy v1 direct single-shot private reply compatibility (only used if opening_dm=False)
    direct_private_reply_text: str | None = Field(default=None, max_length=_MAX_MSG_LEN)

    @field_validator("media_ids")
    @classmethod
    def clean_media_ids(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))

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
    def validate_workflow_rules(self) -> CommentToDmConfigV2:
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

        # META POLICY GUARD: Any multi-step interactive block (Follow Verification,
        # Link DM, Follow-up DM, Email Collection) REQUIRES Opening DM first to
        # obtain user consent and open Meta's 24-hour Standard Messaging Window!
        needs_2way_window = (
            self.follow_verification.enabled
            or self.email_collection.enabled
            or self.link_dm.enabled
            or self.followup_dm.enabled
        )
        if needs_2way_window and not self.opening_dm.enabled:
            raise ValueError(
                "opening_dm must be enabled when follow_verification, email_collection, "
                "link_dm, or followup_dm is enabled (Meta requires user interaction before sending follow-up DMs)"
            )

        if self.followup_dm.enabled and not self.link_dm.enabled:
            raise ValueError("followup_dm requires link_dm to be enabled")

        if self.followup_dm.enabled and not self.link_dm.track_clicks:
            raise ValueError(
                "link_dm.track_clicks must be true when followup_dm is enabled"
            )

        if (
            not self.public_reply.enabled
            and not self.opening_dm.enabled
            and not self.direct_private_reply_text
        ):
            raise ValueError(
                "At least one action (public_reply or opening_dm) must be enabled"
            )

        return self


class InstagramCommentToDmTemplateV2(BaseAutomationTemplate):
    metadata = TemplateMetadata(
        platform=Platform.INSTAGRAM.value,
        slug="comment_to_dm",
        name="Comment to DM",
        description=(
            "Interactive Comment-to-DM workflow: Opening DM button, optional Follow "
            "Verification loop, optional Email Collection, Tracked Link DM, and "
            "conditional Follow-up DM."
        ),
        category="lead_generation",
        icon="message-circle",
        version=2,
        schema_version=2,
        trigger_type="instagram.comment.created",
        supported_conditions=(
            "media_scope",
            "exclude_comment_replies",
            "keyword_match",
            "instagram.is_follower",
            "tracking.link_clicked",
            "input.valid_email",
        ),
        supported_actions=(
            "instagram.public_comment_reply",
            "instagram.opening_dm",
            "instagram.send_follow_prompt_dm",
            "instagram.send_link_dm",
            "instagram.send_text_dm",
            "instagram.private_comment_reply",
        ),
        required_capabilities=(CAP_IG_COMMENTS_RECEIVE,),
        optional_capabilities=(
            CAP_IG_COMMENTS_PUBLIC_REPLY,
            CAP_IG_COMMENTS_PRIVATE_REPLY,
            CAP_IG_MEDIA_LIST,
            CAP_IG_INTERACTIVE_TEMPLATES,
            CAP_IG_DM_SEND,
            CAP_IG_FOLLOW_GATE_CONSENTED_DM,
        ),
        unsupported_capabilities=(CAP_IG_FOLLOW_GATE_COMMENT_TIME,),
    )
    config_model = CommentToDmConfigV2

    def upgrade_config(
        self,
        raw_config: dict[str, Any],
        *,
        from_version: int,
    ) -> dict[str, Any]:
        """Seamlessly upgrade saved Phase 5 v1 automations to v2 without breaking them!"""
        if from_version == 2:
            return raw_config
        if from_version != 1:
            return super().upgrade_config(raw_config, from_version=from_version)

        pub = raw_config.get("public_reply") or {}
        priv = raw_config.get("private_reply") or {}
        priv_enabled = bool(priv.get("enabled", False))
        priv_parts = [str(priv.get("text") or "").strip()]
        if priv.get("follow_cta_text"):
            priv_parts.append(str(priv["follow_cta_text"]).strip())
        if priv.get("optional_link_url"):
            priv_parts.append(str(priv["optional_link_url"]).strip())
        combined_v1_dm = "\n\n".join(p for p in priv_parts if p)

        return {
            "media_scope": raw_config.get("media_scope", "specific_media"),
            "media_ids": list(raw_config.get("media_ids") or []),
            "include_comment_replies": bool(
                raw_config.get("include_comment_replies", False)
            ),
            "keyword_matching_enabled": bool(
                raw_config.get("keyword_matching_enabled", True)
            ),
            "keywords": list(raw_config.get("keywords") or []),
            "match_mode": raw_config.get("match_mode", KeywordMatchMode.CONTAINS.value),
            "case_sensitive": bool(raw_config.get("case_sensitive", False)),
            "normalize_text": bool(raw_config.get("normalize_text", True)),
            "public_reply": {
                "enabled": bool(pub.get("enabled", False)),
                "replies": list(pub.get("replies") or []),
                "randomize": bool(pub.get("randomize", True)),
                "max_replies_per_user_per_media": pub.get(
                    "max_replies_per_user_per_media", 1
                ),
                "continue_on_failure": bool(
                    raw_config.get("continue_on_public_reply_failure", True)
                ),
            },
            # Legacy v1 ran as a single direct private reply without waiting for click!
            "opening_dm": {"enabled": False},
            "follow_verification": {"enabled": False},
            "email_collection": {"enabled": False},
            "link_dm": {"enabled": False},
            "followup_dm": {"enabled": False},
            "direct_private_reply_text": combined_v1_dm if priv_enabled else None,
        }

    def required_capabilities_for_config(self, config: BaseModel) -> tuple[str, ...]:
        assert isinstance(config, CommentToDmConfigV2)
        caps: list[str] = [CAP_IG_COMMENTS_RECEIVE]
        if config.public_reply.enabled:
            caps.append(CAP_IG_COMMENTS_PUBLIC_REPLY)
        if config.opening_dm.enabled or config.direct_private_reply_text:
            caps.append(CAP_IG_COMMENTS_PRIVATE_REPLY)
        if (
            config.opening_dm.enabled
            and config.opening_dm.delivery_format == "button_template"
        ) or config.link_dm.enabled or config.follow_verification.enabled:
            caps.append(CAP_IG_INTERACTIVE_TEMPLATES)
        if config.follow_verification.enabled:
            caps.append(CAP_IG_FOLLOW_GATE_CONSENTED_DM)
        if config.followup_dm.enabled or config.email_collection.enabled:
            caps.append(CAP_IG_DM_SEND)
        return tuple(dict.fromkeys(caps))

    def compile_plan(self, config: BaseModel) -> CompiledWorkflowPlan:
        """
        Compile `CommentToDmConfigV2` into a deterministic, branch-capable
        `CompiledWorkflowPlan` for `AutomationExecutorV2`!
        """
        assert isinstance(config, CommentToDmConfigV2)
        steps: list[CompiledStep] = []
        order = 0

        def add(step: CompiledStep) -> None:
            nonlocal order
            steps.append(step)
            order += 1

        # 1. Trigger Conditions (media_scope, reply filter, keyword_match) — UNCHANGED!
        if config.media_scope == "specific_media":
            add(
                CompiledStep(
                    step_id="media_scope_check",
                    step_type=StepType.CONDITION,
                    step_order=order,
                    condition_type="media_scope",
                    config={"media_ids": list(config.media_ids)},
                    on_false="end",
                )
            )
        if not config.include_comment_replies:
            add(
                CompiledStep(
                    step_id="comment_reply_filter",
                    step_type=StepType.CONDITION,
                    step_order=order,
                    condition_type="exclude_comment_replies",
                    config={},
                    on_false="end",
                )
            )
        if config.keyword_matching_enabled:
            add(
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

        # 2. Optional Public Comment Reply (Decision 6)
        if config.public_reply.enabled:
            add(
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
                    continue_on_error=config.public_reply.continue_on_failure,
                    max_retries=2,
                )
            )

        # Legacy v1 single-shot direct private reply path (when opening_dm is disabled)
        if not config.opening_dm.enabled:
            if config.direct_private_reply_text:
                add(
                    CompiledStep(
                        step_id="private_comment_reply",
                        step_type=StepType.ACTION,
                        step_order=order,
                        action_type="instagram.private_comment_reply",
                        config={"text": config.direct_private_reply_text},
                        next_step_id="end",
                        continue_on_error=False,
                        max_retries=1,
                    )
                )
            return CompiledWorkflowPlan(
                platform=self.metadata.platform,
                template_slug=self.metadata.slug,
                schema_version=self.metadata.schema_version,
                trigger_type=self.metadata.trigger_type,
                steps=tuple(steps),
            )

        # Pre-calculate target entry step IDs for clean explicit branching!
        email_enabled = config.email_collection.enabled
        email_pos = config.email_collection.position
        link_step_id = "send_link_dm" if config.link_dm.enabled else "end"
        post_follow_target = (
            "send_email_prompt"
            if (email_enabled and email_pos == "before_link")
            else link_step_id
        )
        after_link_target = (
            "send_email_prompt"
            if (email_enabled and email_pos == "after_link")
            else (
                "delay_before_followup"
                if config.followup_dm.enabled
                else "end"
            )
        )
        after_followup_target = (
            "send_email_prompt"
            if (email_enabled and email_pos == "after_followup")
            else "end"
        )
        after_email_target = (
            link_step_id
            if email_pos == "before_link"
            else (
                "delay_before_followup"
                if (email_pos == "after_link" and config.followup_dm.enabled)
                else "end"
            )
        )

        # 3. Interactive Opening DM + Wait for Button Click (establishes consent + 24h window!)
        add(
            CompiledStep(
                step_id="opening_dm",
                step_type=StepType.ACTION,
                step_order=order,
                action_type="instagram.opening_dm",
                config={
                    "message": config.opening_dm.message,
                    "button_text": config.opening_dm.button_text,
                    "delivery_format": config.opening_dm.delivery_format,
                    "fallback_to_text_on_template_rejection": (
                        config.opening_dm.fallback_to_text_on_template_rejection
                    ),
                },
                next_step_id="wait_opening_click",
                max_retries=1,
            )
        )
        add(
            CompiledStep(
                step_id="wait_opening_click",
                step_type=StepType.WAIT,
                step_order=order,
                config={"waiting_reason": "wait_opening_click"},
                next_step_id=(
                    "check_follow_status"
                    if config.follow_verification.enabled
                    else post_follow_target
                ),
                timeout_step_id="end",
                timeout_seconds=config.opening_dm.wait_timeout_hours * 3600,
                wait_event_types=(
                    "instagram.postback.received",
                    "instagram.message.received",
                ),
            )
        )

        # 4. Optional Consented Follow Verification Branch + Capped Loop!
        if config.follow_verification.enabled:
            fv = config.follow_verification
            add(
                CompiledStep(
                    step_id="check_follow_status",
                    step_type=StepType.BRANCH,
                    step_order=order,
                    condition_type="instagram.is_follower",
                    config={
                        "max_rechecks": fv.max_rechecks,
                        "on_verification_unavailable": fv.on_verification_unavailable,
                        "on_exhausted": "send_follow_max_retries_msg",
                    },
                    on_true=post_follow_target,
                    on_false="send_follow_prompt_dm",
                    allow_reentry=True,
                )
            )
            add(
                CompiledStep(
                    step_id="send_follow_prompt_dm",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_follow_prompt_dm",
                    config={
                        "prompt_message": fv.prompt_message,
                        "not_following_retry_message": fv.not_following_retry_message,
                        "visit_profile_button_text": fv.visit_profile_button_text,
                        "verify_button_text": fv.verify_button_text,
                    },
                    next_step_id="wait_follow_recheck",
                    allow_reentry=True,
                    max_retries=1,
                )
            )
            add(
                CompiledStep(
                    step_id="wait_follow_recheck",
                    step_type=StepType.WAIT,
                    step_order=order,
                    config={"waiting_reason": "wait_follow_recheck"},
                    next_step_id="check_follow_status",  # Loops cleanly back to check!
                    timeout_step_id="end",
                    timeout_seconds=22 * 3600,
                    wait_event_types=(
                        "instagram.postback.received",
                        "instagram.message.received",
                    ),
                    allow_reentry=True,
                )
            )
            add(
                CompiledStep(
                    step_id="send_follow_max_retries_msg",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_text_dm",
                    config={
                        "message": fv.max_rechecks_exceeded_message,
                        "purpose": "follow_max_retries_stop",
                    },
                    next_step_id="end",
                    max_retries=1,
                )
            )

        # 5. Optional Email Collection Block (default: `before_link`!)
        if email_enabled:
            ec = config.email_collection
            add(
                CompiledStep(
                    step_id="send_email_prompt",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_text_dm",
                    config={
                        "message": ec.prompt_message,
                        "purpose": "email_prompt",
                    },
                    next_step_id="wait_email_reply",
                    max_retries=1,
                )
            )
            add(
                CompiledStep(
                    step_id="wait_email_reply",
                    step_type=StepType.WAIT,
                    step_order=order,
                    config={"waiting_reason": "wait_email_reply"},
                    next_step_id="validate_email_reply",
                    timeout_step_id=after_email_target,
                    timeout_seconds=ec.wait_timeout_hours * 3600,
                    wait_event_types=("instagram.message.received",),
                    allow_reentry=True,
                )
            )
            add(
                CompiledStep(
                    step_id="validate_email_reply",
                    step_type=StepType.BRANCH,
                    step_order=order,
                    condition_type="input.valid_email",
                    config={
                        "max_attempts": ec.max_attempts,
                        "on_exhausted": after_email_target,
                    },
                    on_true="send_email_confirmation",
                    on_false="send_email_retry_prompt",
                    allow_reentry=True,
                )
            )
            add(
                CompiledStep(
                    step_id="send_email_retry_prompt",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_text_dm",
                    config={
                        "message": ec.invalid_email_message,
                        "purpose": "email_invalid_retry",
                    },
                    next_step_id="wait_email_reply",
                    allow_reentry=True,
                    max_retries=1,
                )
            )
            add(
                CompiledStep(
                    step_id="send_email_confirmation",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_text_dm",
                    config={
                        "message": ec.confirmation_message,
                        "purpose": "email_confirmation",
                    },
                    next_step_id=after_email_target,
                    max_retries=1,
                )
            )

        # 6. Send Link DM (Button Template + Tracked Redirect URL!)
        if config.link_dm.enabled:
            add(
                CompiledStep(
                    step_id="send_link_dm",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_link_dm",
                    config={
                        "message": config.link_dm.message,
                        "link_url": config.link_dm.link_url,
                        "button_text": config.link_dm.button_text,
                        "track_clicks": config.link_dm.track_clicks,
                    },
                    next_step_id=after_link_target,
                    max_retries=1,
                )
            )

        # 7. Conditional Delayed Follow-Up DM (if Link Not Clicked, <= 23h Meta Cap!)
        if config.followup_dm.enabled:
            add(
                CompiledStep(
                    step_id="delay_before_followup",
                    step_type=StepType.DELAY,
                    step_order=order,
                    timeout_seconds=config.followup_dm.delay_minutes * 60,
                    next_step_id="check_link_clicked",
                )
            )
            add(
                CompiledStep(
                    step_id="check_link_clicked",
                    step_type=StepType.BRANCH,
                    step_order=order,
                    condition_type="tracking.link_clicked",
                    config={},
                    on_true=after_followup_target,    # Clicked -> SKIP follow-up!
                    on_false="send_followup_dm",      # Not clicked -> send reminder!
                )
            )
            add(
                CompiledStep(
                    step_id="send_followup_dm",
                    step_type=StepType.ACTION,
                    step_order=order,
                    action_type="instagram.send_text_dm",
                    config={
                        "message": config.followup_dm.message,
                        "button_text": config.followup_dm.button_text,
                        "link_url": config.link_dm.link_url,
                        "include_link_button": True,
                        "purpose": "link_not_clicked_followup",
                    },
                    next_step_id=after_followup_target,
                    max_retries=1,
                )
            )

        return CompiledWorkflowPlan(
            platform=self.metadata.platform,
            template_slug=self.metadata.slug,
            schema_version=self.metadata.schema_version,
            trigger_type=self.metadata.trigger_type,
            steps=tuple(steps),
        )

    def build_visual_preview(
        self,
        config: CommentToDmConfigV2,
        *,
        sample_username: str = "alex_creator",
    ) -> dict[str, Any]:
        """
        Generates the complete Visual Automation Builder preview payload:
          - Ordered visual blocks (required vs optional, enabled state, branches)
          - Rendered sample DM bubbles for every enabled message
          - Honest Meta policy reminders (e.g. 24h window, 7-day private reply)!
        """
        blocks: list[dict[str, Any]] = [
            {
                "id": "trigger",
                "title": "Instagram Comment Trigger",
                "required": True,
                "enabled": True,
                "summary": {
                    "media_scope": config.media_scope,
                    "selected_media_count": len(config.media_ids),
                    "keywords": config.keywords if config.keyword_matching_enabled else [],
                    "match_mode": config.match_mode.value,
                },
            },
            {
                "id": "public_reply",
                "title": "Public Comment Reply",
                "required": False,
                "enabled": config.public_reply.enabled,
                "preview": (
                    {
                        "text": render_safe_instagram_text(
                            config.public_reply.replies[0],
                            commenter_username=sample_username,
                        )
                    }
                    if config.public_reply.enabled and config.public_reply.replies
                    else None
                ),
            },
            {
                "id": "opening_dm",
                "title": "Opening DM",
                "required": True,
                "enabled": config.opening_dm.enabled,
                "preview": (
                    {
                        "text": render_safe_instagram_text(
                            config.opening_dm.message,
                            commenter_username=sample_username,
                        ),
                        "buttons": [
                            {"type": "postback", "title": config.opening_dm.button_text}
                        ],
                    }
                    if config.opening_dm.enabled
                    else None
                ),
            },
            {
                "id": "follow_verification",
                "title": "Follow Verification",
                "required": False,
                "enabled": config.follow_verification.enabled,
                "branches": ["already_following", "not_following"],
                "preview": (
                    {
                        "not_following_text": render_safe_instagram_text(
                            config.follow_verification.prompt_message,
                            commenter_username=sample_username,
                        ),
                        "buttons": [
                            {
                                "type": "web_url",
                                "title": config.follow_verification.visit_profile_button_text,
                            },
                            {
                                "type": "postback",
                                "title": config.follow_verification.verify_button_text,
                            },
                        ],
                        "max_rechecks": config.follow_verification.max_rechecks,
                        "on_unavailable": config.follow_verification.on_verification_unavailable,
                    }
                    if config.follow_verification.enabled
                    else None
                ),
            },
            {
                "id": "email_collection",
                "title": "Email Collection",
                "required": False,
                "enabled": config.email_collection.enabled,
                "position": config.email_collection.position,
                "preview": (
                    {
                        "prompt_text": render_safe_instagram_text(
                            config.email_collection.prompt_message,
                            commenter_username=sample_username,
                        ),
                        "confirmation_text": render_safe_instagram_text(
                            config.email_collection.confirmation_message,
                            commenter_username=sample_username,
                        ),
                    }
                    if config.email_collection.enabled
                    else None
                ),
            },
            {
                "id": "link_dm",
                "title": "Send Link DM",
                "required": False,
                "enabled": config.link_dm.enabled,
                "preview": (
                    {
                        "text": render_safe_instagram_text(
                            config.link_dm.message,
                            commenter_username=sample_username,
                        ),
                        "buttons": [
                            {
                                "type": "web_url",
                                "title": config.link_dm.button_text,
                                "url": config.link_dm.link_url,
                            }
                        ],
                        "track_clicks": config.link_dm.track_clicks,
                    }
                    if config.link_dm.enabled
                    else None
                ),
            },
            {
                "id": "followup_dm",
                "title": "Follow-up DM (If Link Not Clicked)",
                "required": False,
                "enabled": config.followup_dm.enabled,
                "delay_minutes": config.followup_dm.delay_minutes,
                "preview": (
                    {
                        "text": render_safe_instagram_text(
                            config.followup_dm.message,
                            commenter_username=sample_username,
                        ),
                        "buttons": [
                            {
                                "type": "web_url",
                                "title": config.followup_dm.button_text,
                                "url": config.link_dm.link_url,
                            }
                        ],
                    }
                    if config.followup_dm.enabled
                    else None
                ),
            },
        ]

        plan = self.compile_plan(config)
        return {
            "template_slug": self.metadata.slug,
            "schema_version": self.metadata.schema_version,
            "blocks": blocks,
            "compiled_step_count": len(plan.steps),
            "meta_policy_notices": [
                "Opening DM is sent via Meta Private Replies (1 per comment within 7 days).",
                "Follow Verification, Email Collection, Link DM, and Follow-up DM run inside Meta's 24-hour Standard Messaging Window opened when the user taps the Opening DM button.",
                "Each outbound DM sent uses 1 unit of your organization's `ig.dm_sent` quota.",
            ],
        }


# =============================================================================
# PART 2 — NEW ENDPOINTS TO ADD TO `app/modules/automations/router.py` & `service.py`
# =============================================================================
# IMPORTANT: Place `POST /preview` BEFORE `/{automation_id}` in `automations/router.py`!
#
#   class AutomationPreviewRequest(BaseModel):
#       model_config = ConfigDict(extra="forbid")
#       platform: str = "instagram"
#       template_slug: str = "comment_to_dm"
#       config: dict[str, Any]
#       sample_username: str = Field(default="alex_creator", max_length=50)
#
#   @router.post("/preview")
#   async def preview_automation_config(
#       payload: AutomationPreviewRequest,
#       current_user: OrgUserDep,
#   ) -> dict:
#       tpl = template_registry.get(payload.platform, payload.template_slug)
#       validated = tpl.validate_config(payload.config)
#       preview = (
#           tpl.build_visual_preview(validated, sample_username=payload.sample_username)
#           if hasattr(tpl, "build_visual_preview")
#           else {"valid": True}
#       )
#       return success_response(data=preview, message="Automation preview generated")
#
#   @router.get("/{automation_id}/leads")
#   async def list_automation_leads(
#       automation_id: UUID,
#       current_user: OrgUserDep,
#       limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
#       offset: int = Query(default=0, ge=0),
#   ) -> dict:
#       assert current_user.org_id is not None
#       # Verify tenant ownership of automation first:
#       await service.get_automation(org_id=current_user.org_id, automation_id=automation_id)
#       items, total = await contacts_repo.list_leads_by_automation(
#           get_pool(),
#           org_id=current_user.org_id,
#           automation_id=automation_id,
#           limit=limit,
#           offset=offset,
#       )
#       return success_response(
#           data=CapturedLeadListResponse(
#               items=items, total=total, limit=limit, offset=offset
#           ).model_dump(mode="json"),
#           message="Automation leads retrieved successfully",
#       )


# =============================================================================
# PART 3 — UPDATED `register_instagram_plugin()` (`app/modules/instagram/bootstrap.py`)
# =============================================================================
# Update `register_instagram_plugin()` to register ALL Phase 5.7 handlers:
#
#   def register_instagram_plugin() -> None:
#       platform_policy_registry.register(InstagramPolicyEvaluator())
#       template_registry.register(InstagramCommentToDmTemplate())
#       trigger_registry.register(InstagramCommentCreatedTrigger())
#       trigger_registry.register(InstagramPostbackReceivedTrigger())
#       trigger_registry.register(InstagramMessageReceivedTrigger())
#       condition_registry.register(LinkClickedCondition())
#       condition_registry.register(EmailReplyCondition())
#       condition_registry.register(FollowCheckCondition())
#       action_registry.register(PublicCommentReplyAction())
#       action_registry.register(PrivateCommentReplyAction())
#       action_registry.register(OpeningDmAction())
#       action_registry.register(SendFollowPromptDmAction())
#       action_registry.register(SendLinkDmAction())
#       action_registry.register(SendTextDmAction())
#       register_event_handler(automation_executor.handle_inbound_event)


# =============================================================================
# PART 4 — FINAL ROUTER WIRING (`app/main.py` & `app/api/v1/router.py`)
# =============================================================================
# 1. In `app/main.py` (right before `app.include_router(api_router)`):
#        from app.modules.automations.redirect_router import redirect_router
#        app.include_router(redirect_router)   # Serves GET /r/{short_code} at root!
#
# 2. In `app/api/v1/router.py`:
#        from app.modules.contacts.router import contacts_router
#        api_router_v1.include_router(contacts_router)  # Serves GET /api/v1/contacts
