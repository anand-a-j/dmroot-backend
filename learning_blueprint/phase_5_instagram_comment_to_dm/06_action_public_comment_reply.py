"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 6
===============================================================================
WHERE TO ADD:
    app/modules/instagram/actions/public_comment_reply.py
    (Also create an empty file: app/modules/instagram/actions/__init__.py)

WHAT THIS CODE DOES:
    Implements `PublicCommentReplyAction(ActionHandler)` for
    `instagram.public_comment_reply`:
      1. Evaluates `InstagramPolicyEvaluator.evaluate_action_eligibility(...)`.
      2. Enforces `max_replies_per_user_per_media` frequency limit (prevents
         spamming the same user with public replies on the same post).
      3. Picks one reply variant (randomized or first) and safely renders
         `{{commenter_username}}` (strict string replacement, zero eval!).
      4. Checks `InstagramRateLimiter.acquire_comment_reply()` before calling Meta.
      5. Calls `InstagramClient.reply_to_comment(comment_id, message)` and reports
         `usage_percent` back to the rate limiter.
      6. Classifies Meta errors cleanly:
         - `MetaAuthError` (190) -> marks account `expired` + `FAILED_PERMANENT`
         - `MetaRateLimitError`  -> `FAILED_RETRYABLE(retry_after_seconds=...)`
         - `MetaTransportError` / `MetaTransientError` -> `NEEDS_ATTENTION`
         - Other permanent Meta errors -> `FAILED_PERMANENT`

WHY IT EXISTS:
    Keeps all public-reply business rules, rate limiting, and error classification
    neatly encapsulated in one pluggable `ActionHandler`.
===============================================================================
"""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Callable
from typing import Any

from app.core.database import get_pool
from app.core.enum.platform import Platform
from app.core.security import TokenEncryptionError, decrypt_token
from app.integrations.instagram.client import InstagramClient
from app.integrations.instagram.rate_limiter import get_rate_limiter
from app.integrations.meta.errors import (
    MetaApiError,
    MetaAuthError,
    MetaRateLimitError,
    MetaTransientError,
    MetaTransportError,
)
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations import execution_repository as exec_repo
from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionOutcomeStatus,
    ActionResult,
)
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.instagram.capabilities import CAP_IG_COMMENTS_PUBLIC_REPLY

logger = logging.getLogger(__name__)

_USERNAME_VAR_RE = re.compile(r"\{\{\s*commenter_username\s*\}\}")


def render_safe_instagram_text(
    template_text: str,
    *,
    commenter_username: str | None,
) -> str:
    """Safe allow-listed placeholder substitution (never Jinja or eval)."""
    replacement = (
        commenter_username.strip().lstrip("@")
        if commenter_username and commenter_username.strip()
        else "there"
    )
    return _USERNAME_VAR_RE.sub(replacement, template_text).strip()


class PublicCommentReplyAction(ActionHandler):
    action_type = "instagram.public_comment_reply"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_COMMENTS_PUBLIC_REPLY,)

    def __init__(
        self,
        *,
        client_factory: Callable[..., Any] = InstagramClient,
    ) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        event = ctx.trigger_context.event
        account = ctx.trigger_context.account
        comment_id = event.external_event_id
        media_id = ctx.trigger_context.media_id

        # 1. Runtime Meta policy & scope check
        policy = platform_policy_registry.get(self.platform)
        eligibility = policy.evaluate_action_eligibility(
            account,
            action_type=self.action_type,
            event_context={
                "comment_id": comment_id,
                "occurred_at": event.occurred_at,
            },
        )
        if not eligibility.is_eligible:
            first = eligibility.reasons[0]
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code=first.code,
                error_message=first.message,
            )

        # 2. Frequency cap: max public replies per user per media
        max_per_user = ctx.step_config.get("max_replies_per_user_per_media")
        if max_per_user is not None and event.sender_id and media_id:
            prior_count = await exec_repo.count_public_replies_for_actor_on_media(
                get_pool(),
                org_id=ctx.org_id,
                connected_account_id=account.account_id,
                external_actor_id=event.sender_id,
                media_id=media_id,
            )
            if prior_count >= int(max_per_user):
                return ActionResult(
                    status=ActionOutcomeStatus.SKIPPED,
                    error_code="PUBLIC_REPLY_FREQUENCY_LIMIT",
                    error_message="Max public replies per user on this post already reached",
                    metadata={"media_id": media_id, "prior_count": prior_count},
                )

        # 3. Pick reply text & render safe variables
        replies: list[str] = list(ctx.step_config.get("replies") or [])
        if not replies:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code="EMPTY_REPLY_CONFIG",
                error_message="No public reply variants configured",
            )
        chosen = (
            random.choice(replies)
            if ctx.step_config.get("randomize", True)
            else replies[0]
        )
        rendered = render_safe_instagram_text(
            chosen,
            commenter_username=event.sender_username,
        )

        # 4. Per-account Redis sliding-window rate limit check
        limiter = get_rate_limiter()
        wait_seconds = await limiter.acquire_comment_reply(account.platform_account_id)
        if wait_seconds > 0:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_RETRYABLE,
                retry_after_seconds=wait_seconds,
                error_code="RATE_LIMITED_LOCAL",
                error_message="Deferred due to Instagram comment reply rate limit",
            )

        # 5. Fetch & decrypt token strictly in memory for the single API call
        db = get_pool()
        token_ctx = await accounts_repo.get_token_context(
            db,
            org_id=ctx.org_id,
            account_id=account.account_id,
        )
        if token_ctx is None:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code="ACCOUNT_NOT_ACTIVE",
                error_message="Connected account token unavailable",
            )

        try:
            access_token = decrypt_token(token_ctx["ciphertext"])
        except TokenEncryptionError:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code="TOKEN_DECRYPTION_FAILED",
                error_message="Stored credentials could not be decrypted",
            )

        client = self._client_factory(
            access_token=access_token,
            login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
            account_id=token_ctx["platform_account_id"],
        )

        # 6. Execute POST /{comment_id}/replies and classify outcome
        try:
            reply_res = await client.reply_to_comment(
                comment_id=comment_id,
                message=rendered,
            )
        except MetaAuthError as exc:
            await accounts_repo.mark_expired(
                db, org_id=ctx.org_id, account_id=account.account_id
            )
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code="META_AUTH_EXPIRED",
                error_message=str(exc),
            )
        except MetaRateLimitError as exc:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_RETRYABLE,
                retry_after_seconds=exc.retry_after or 60.0,
                error_code="META_RATE_LIMITED",
                error_message=str(exc),
            )
        except (MetaTransportError, MetaTransientError) as exc:
            logger.warning(
                "ig_public_reply_uncertain_outcome",
                extra={
                    "execution_id": str(ctx.execution_id),
                    "error": type(exc).__name__,
                },
            )
            return ActionResult(
                status=ActionOutcomeStatus.NEEDS_ATTENTION,
                error_code="UNCERTAIN_DELIVERY",
                error_message=str(exc),
            )
        except MetaApiError as exc:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code="META_API_ERROR",
                error_message=str(exc),
            )

        await limiter.report_usage(account.platform_account_id, reply_res.usage_percent)
        return ActionResult(
            status=ActionOutcomeStatus.SUCCEEDED,
            provider_reference_id=reply_res.reply_id,
            metadata={"media_id": media_id} if media_id else {},
        )
