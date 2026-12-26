"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 5
===============================================================================
WHERE TO ADD:
    app/modules/instagram/triggers.py

WHAT THIS CODE DOES:
    Implements `InstagramCommentCreatedTrigger(TriggerHandler)` for the
    canonical `instagram.comment.created` event:
      1. `is_specific_match()`: tells `AutomationExecutor` to rank automations
         targeting a specific Reel/Post ahead of catch-all `all_media` rules.
      2. `prepare_context()`: if a webhook omitted `media.id` AND an active
         automation uses `specific_media`, calls `InstagramClient.get_comment()`
         to hydrate `media_id` cleanly (Section 9 edge case!).

WHY IT EXISTS:
    Demonstrates how platform-specific trigger behavior plugs into Phase 4's
    shared `TriggerRegistry` cleanly without touching `AutomationExecutor`.
===============================================================================
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.database import get_pool
from app.core.enum.platform import Platform
from app.core.security import TokenEncryptionError, decrypt_token
from app.integrations.events import InboundEvent
from app.integrations.instagram.client import InstagramClient
from app.integrations.meta.errors import MetaApiError
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations.capabilities import AccountCapabilityContext
from app.modules.automations.engine.triggers import TriggerContext, TriggerHandler
from app.modules.connected_accounts import repository as accounts_repo

logger = logging.getLogger(__name__)


class InstagramCommentCreatedTrigger(TriggerHandler):
    trigger_type = "instagram.comment.created"
    platform = Platform.INSTAGRAM.value

    def is_specific_match(
        self,
        automation_config: dict[str, Any],
        context: TriggerContext,
    ) -> bool:
        if automation_config.get("media_scope") != "specific_media":
            return False
        media_ids = automation_config.get("media_ids") or []
        return bool(context.media_id and context.media_id in media_ids)

    async def prepare_context(
        self,
        event: InboundEvent,
        account: AccountCapabilityContext,
        *,
        needs_media_hydration: bool = False,
    ) -> TriggerContext:
        hydrated: dict[str, Any] = {}

        if needs_media_hydration and event.media_id is None and event.external_event_id:
            token_ctx = await accounts_repo.get_token_context(
                get_pool(),
                org_id=event.org_id,
                account_id=event.connected_account_id,
            )
            if token_ctx is not None:
                try:
                    client = InstagramClient(
                        access_token=decrypt_token(token_ctx["ciphertext"]),
                        login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
                        account_id=token_ctx["platform_account_id"],
                    )
                    details = await client.get_comment(
                        comment_id=event.external_event_id
                    )
                    if details.media_id:
                        hydrated["media_id"] = details.media_id
                    if event.text is None and details.text is not None:
                        hydrated["text"] = details.text
                except (MetaApiError, TokenEncryptionError) as exc:
                    logger.warning(
                        "instagram_comment_hydration_failed",
                        extra={
                            "account_id": str(event.connected_account_id),
                            "comment_id": event.external_event_id,
                            "error": type(exc).__name__,
                        },
                    )

        return TriggerContext(
            event=event,
            account=account,
            hydrated_fields=hydrated,
        )
