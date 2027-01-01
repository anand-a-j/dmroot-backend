"""
Reusable 24-hour standard DM action (`instagram.send_text_dm`) powering:
  - Conditional Follow-up Reminder DM (reusing the tracked link Button Template)
  - Email Collection Prompt, Invalid Email Retry, and Confirmation DM
  - Follow Verification Max-Attempts Friendly Stop Message
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.core.enum.platform import Platform
from app.integrations.instagram.client import (
    InstagramButton,
    InstagramClient,
    SendResult,
)
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionResult,
)
from app.modules.instagram.actions.dm_billing_helper import execute_metered_instagram_dm
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import CAP_IG_DM_SEND


class SendTextDmAction(ActionHandler):
    action_type = "instagram.send_text_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_DM_SEND,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        state = ctx.state_data
        recipient_igsid = state.get("recipient_igsid")
        text = render_safe_instagram_text(
            str(ctx.step_config.get("message") or ""),
            commenter_username=ctx.trigger_context.event.sender_username,
        )
        include_link_btn = bool(ctx.step_config.get("include_link_button", False))
        button_text = str(
            ctx.step_config.get("button_text") or "Get Your Resource"
        ).strip()
        link_url = state.get("delivered_link_url") or ctx.step_config.get("link_url")

        async def _send(client: Any) -> SendResult:
            if include_link_btn and link_url:
                return await client.send_button_template(
                    recipient_id=str(recipient_igsid),
                    text=text,
                    buttons=[
                        InstagramButton(
                            type="web_url",
                            title=button_text,
                            url=str(link_url),
                        )
                    ],
                )
            return await client.send_message(
                recipient_id=str(recipient_igsid),
                text=text,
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
            send_fn=_send,
            extra_metadata={"dm_purpose": ctx.step_config.get("purpose", "text_dm")},
        )
