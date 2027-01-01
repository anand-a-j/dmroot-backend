"""
Public bot-filtered short-link redirect router (`GET /r/{short_code}`).

Filters out `HEAD` requests and Meta/social link-preview crawlers so automated
prefetches never falsely cancel conditional Follow-up DMs.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.core.database import get_pool
from app.modules.automations import tracked_link_repository as link_repo

_PREVIEW_BOT_PATTERNS: tuple[str, ...] = (
    "facebookexternalhit",
    "facebot",
    "meta-externalagent",
    "meta-externalfetcher",
    "twitterbot",
    "slackbot",
    "discordbot",
    "linkedinbot",
    "whatsapp/",
    "telegrambot",
    "preview",
    "crawler",
    "spider",
    "bot/",
)


def is_preview_bot_request(method: str, user_agent: str | None) -> bool:
    """
    Detect Meta & social link-preview crawlers so automated prefetches never
    falsely count as human link clicks.
    """
    if method.upper() != "GET":
        return True
    if not user_agent or not user_agent.strip():
        return True
    ua = user_agent.lower()
    return any(pattern in ua for pattern in _PREVIEW_BOT_PATTERNS)


router = APIRouter(tags=["tracked-links"])


@router.api_route(
    "/r/{short_code}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def follow_tracked_link(short_code: str, request: Request) -> RedirectResponse:
    """
    Public short-link redirect endpoint for Link DM click tracking.
    Open-redirect safe: destination URL is always loaded from PostgreSQL.
    """
    if not short_code or len(short_code) > 32:
        raise HTTPException(status_code=404, detail="Link not found")

    is_bot = is_preview_bot_request(
        method=request.method,
        user_agent=request.headers.get("user-agent"),
    )
    destination = await link_repo.lookup_and_record_click(
        get_pool(),
        short_code=short_code,
        is_bot=is_bot,
        now=datetime.now(UTC),
    )
    if not destination:
        raise HTTPException(status_code=404, detail="Link not found or expired")

    parsed = urlsplit(destination)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=404, detail="Invalid link destination")

    return RedirectResponse(
        url=destination,
        status_code=302,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Referrer-Policy": "no-referrer",
        },
    )
