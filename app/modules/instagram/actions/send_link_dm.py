"""
Resource Link DM action (`instagram.send_link_dm`).
Creates an idempotent tracked short redirect URL (`/r/{short_code}`) when click
tracking is enabled, and delivers a Meta Button Template (`web_url` button).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.core.database import get_pool
from app.core.enum.platform import Platform
from app.integrations.instagram.client import InstagramButton, InstagramClient
from app.modules.automations import tracked_link_repository as link_repo
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionResult,
)
from app.modules.instagram.actions.dm_billing_helper import execute_metered_instagram_dm
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import CAP_IG_INTERACTIVE_TEMPLATES


class SendLinkDmAction(ActionHandler):
    action_type = "instagram.send_link_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_INTERACTIVE_TEMPLATES,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        state = ctx.state_data
        account = ctx.trigger_context.account
        recipient_igsid = state.get("recipient_igsid")
        destination_url = str(ctx.step_config.get("link_url") or "").strip()
        button_text = str(
            ctx.step_config.get("button_text") or "Get Your Resource"
        ).strip()
        text = render_safe_instagram_text(
            str(ctx.step_config.get("message") or ""),
            commenter_username=ctx.trigger_context.event.sender_username,
        )
        track_clicks = bool(ctx.step_config.get("track_clicks", True))

        public_base = settings.public_api_base_url.rstrip("/")
        tracked_link_id: UUID | None = None
        delivery_url = destination_url

        if track_clicks and public_base:
            row = await link_repo.get_or_create_tracked_link(
                get_pool(),
                org_id=ctx.org_id,
                automation_id=ctx.automation_id,
                execution_id=ctx.execution_id,
                connected_account_id=account.account_id,
                platform=self.platform,
                step_id=ctx.step_id,
                destination_url=destination_url,
            )
            tracked_link_id = row["id"]
            delivery_url = f"{public_base}/r/{row['short_code']}"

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
                buttons=[
                    InstagramButton(
                        type="web_url",
                        title=button_text,
                        url=delivery_url,
                    )
                ],
            ),
            extra_metadata={
                "tracked_link_id": str(tracked_link_id) if tracked_link_id else None,
                "tracking_enabled": tracked_link_id is not None,
            },
            state_updates_builder=lambda _res: (
                {
                    "tracked_link_id": str(tracked_link_id),
                    "delivered_link_url": delivery_url,
                }
                if tracked_link_id is not None
                else {"delivered_link_url": delivery_url}
            ),
        )
