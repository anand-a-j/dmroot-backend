"""
Branch B Follow Prompt DM action (`instagram.send_follow_prompt_dm`).
Sends a Button Template with a `Visit Profile` web_url button (when account
username is known) + a signed `I'm Following!` postback button for re-checking.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.core.enum.platform import Platform
from app.integrations.instagram.client import InstagramButton, InstagramClient
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionResult,
)
from app.modules.automations.engine.executor import build_postback_token
from app.modules.instagram.actions.dm_billing_helper import execute_metered_instagram_dm
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import CAP_IG_INTERACTIVE_TEMPLATES


class SendFollowPromptDmAction(ActionHandler):
    action_type = "instagram.send_follow_prompt_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_INTERACTIVE_TEMPLATES,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        state = ctx.state_data
        account = ctx.trigger_context.account
        recipient_igsid = state.get("recipient_igsid")
        attempts = int(state.get("follow_check_attempts", 1))

        raw_msg = (
            ctx.step_config.get("not_following_retry_message")
            if attempts > 1 and ctx.step_config.get("not_following_retry_message")
            else ctx.step_config.get("prompt_message")
        )
        text = render_safe_instagram_text(
            str(
                raw_msg
                or "Please follow our Instagram account first, then tap below!"
            ),
            commenter_username=ctx.trigger_context.event.sender_username,
        )

        visit_btn_text = str(
            ctx.step_config.get("visit_profile_button_text") or "Visit Profile"
        ).strip()
        verify_btn_text = str(
            ctx.step_config.get("verify_button_text") or "I'm Following!"
        ).strip()

        verify_token = build_postback_token(
            execution_id=ctx.execution_id,
            step_id="wait_follow_recheck",
            tag=f"verify_follow_{attempts}",
        )

        buttons: list[InstagramButton] = []
        if account.username and account.username.strip():
            clean_handle = account.username.strip().lstrip("@")
            buttons.append(
                InstagramButton(
                    type="web_url",
                    title=visit_btn_text,
                    url=f"https://www.instagram.com/{clean_handle}/",
                )
            )
        buttons.append(
            InstagramButton(
                type="postback",
                title=verify_btn_text,
                payload=verify_token,
            )
        )

        return await execute_metered_instagram_dm(
            ctx=ctx,
            action_type=self.action_type,
            event_context={
                "recipient_igsid": recipient_igsid,
                "last_user_interaction_at": state.get("last_user_interaction_at"),
            },
            is_private_reply=False,
            client_factory=self._client_factory,
            send_fn=lambda client: client.send_button_template(
                recipient_id=str(recipient_igsid),
                text=text,
                buttons=buttons,
            ),
            extra_metadata={"follow_prompt_attempt": attempts},
        )
