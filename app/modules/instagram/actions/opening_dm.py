"""
Interactive Opening DM action (`instagram.opening_dm`) sent via Meta Private Replies.
Uses Button Template with an HMAC-signed Postback button by default, with automatic
Meta compatibility fallback (Quick Reply -> Plain Text prompt) inside the same
billing quota reservation if Meta rejects templates on `comment_id`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.core.database import get_pool
from app.core.enum.platform import Platform
from app.integrations.instagram.client import (
    InstagramButton,
    InstagramClient,
    InstagramQuickReply,
    SendResult,
)
from app.integrations.meta.errors import MetaInvalidRequestError
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionOutcomeStatus,
    ActionResult,
)
from app.modules.automations.engine.executor import build_postback_token
from app.modules.contacts import repository as contacts_repo
from app.modules.instagram.actions.dm_billing_helper import execute_metered_instagram_dm
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import CAP_IG_COMMENTS_PRIVATE_REPLY


class OpeningDmAction(ActionHandler):
    action_type = "instagram.opening_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_COMMENTS_PRIVATE_REPLY,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        event = ctx.trigger_context.event
        account = ctx.trigger_context.account
        comment_id = event.external_event_id
        message_text = render_safe_instagram_text(
            str(ctx.step_config.get("message") or ""),
            commenter_username=event.sender_username,
        )
        button_text = str(
            ctx.step_config.get("button_text") or "Send me the link"
        ).strip()
        delivery_format = str(
            ctx.step_config.get("delivery_format") or "button_template"
        )
        allow_fallback = bool(
            ctx.step_config.get("fallback_to_text_on_template_rejection", True)
        )

        postback_token = build_postback_token(
            execution_id=ctx.execution_id,
            step_id="wait_opening_click",
            tag="opening_cta",
        )
        delivered_via: dict[str, str] = {"format": delivery_format}

        async def _send_opening(client: Any) -> SendResult:
            if delivery_format == "button_template":
                try:
                    return await client.send_private_reply_with_buttons(
                        comment_id=comment_id,
                        text=message_text,
                        buttons=[
                            InstagramButton(
                                type="postback",
                                title=button_text,
                                payload=postback_token,
                            )
                        ],
                    )
                except MetaInvalidRequestError:
                    if not allow_fallback:
                        raise
                    try:
                        delivered_via["format"] = "quick_reply_fallback"
                        return await client.send_private_reply_with_quick_replies(
                            comment_id=comment_id,
                            text=message_text,
                            quick_replies=[
                                InstagramQuickReply(
                                    title=button_text,
                                    payload=postback_token,
                                )
                            ],
                        )
                    except MetaInvalidRequestError:
                        delivered_via["format"] = "text_prompt_fallback"
                        prompt = (
                            f'{message_text}\n\nReply with "{button_text}" to continue.'
                        )
                        return await client.send_private_reply(
                            comment_id=comment_id,
                            text=prompt,
                        )

            if delivery_format == "quick_reply":
                return await client.send_private_reply_with_quick_replies(
                    comment_id=comment_id,
                    text=message_text,
                    quick_replies=[
                        InstagramQuickReply(
                            title=button_text,
                            payload=postback_token,
                        )
                    ],
                )

            return await client.send_private_reply(
                comment_id=comment_id,
                text=message_text,
            )

        result = await execute_metered_instagram_dm(
            ctx=ctx,
            action_type=self.action_type,
            event_context={
                "comment_id": comment_id,
                "occurred_at": event.occurred_at,
            },
            is_private_reply=True,
            client_factory=self._client_factory,
            send_fn=_send_opening,
            extra_metadata=delivered_via,
            state_updates_builder=lambda res: (
                {"recipient_igsid": res.recipient_id} if res.recipient_id else {}
            ),
        )

        if result.status is ActionOutcomeStatus.SUCCEEDED:
            igsid = result.state_updates.get("recipient_igsid") or event.sender_id
            if igsid:
                contact = await contacts_repo.upsert_contact(
                    get_pool(),
                    org_id=ctx.org_id,
                    connected_account_id=account.account_id,
                    platform=self.platform,
                    external_user_id=str(igsid),
                    username=event.sender_username,
                )
                merged_updates = dict(result.state_updates)
                merged_updates["contact_id"] = str(contact.id)
                return ActionResult(
                    status=result.status,
                    provider_reference_id=result.provider_reference_id,
                    usage_reservation_id=result.usage_reservation_id,
                    metadata={**result.metadata, **delivered_via},
                    state_updates=merged_updates,
                )

        return result
