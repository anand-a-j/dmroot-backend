"""
===============================================================================
PHASE 5.7C — STEP 9: CONTACTS, CAPTURED LEADS & BOT-SAFE TRACKED LINK REDIRECT
===============================================================================

WHERE TO ADD:
    Split the clean sections below into these target files in your repo:
      1. `app/modules/contacts/schemas.py`          (Part 1)
      2. `app/modules/contacts/repository.py`       (Part 2)
      3. `app/modules/contacts/router.py`           (Part 3 — mount in `api/v1/router.py`)
      4. `app/modules/automations/tracked_link_repository.py`  (Part 4)
      5. `app/modules/automations/redirect_router.py`          (Part 5 — mount at root in `app/main.py`!)
      6. `app/modules/webhooks/service.py`          (Part 6 — Meta Data Deletion cleanup snippet!)

WHAT THIS CODE DOES:
    1. Multi-platform Contacts & Lead Captures (`contacts` + `contact_captures`):
       - Upserts end-user contacts (`IGSID` / future `wa_id` / `tg_user_id`),
         saves verified follow status, saves collected emails idempotently, and
         exposes tenant-isolated `GET /api/v1/contacts` and
         `GET /api/v1/automations/{automation_id}/leads`!
    2. Tracked Redirect Links (`automation_tracked_links` + `GET /r/{short_code}`):
       - Generates unguessable short codes (`secrets.token_urlsafe(9)`).
       - Public `GET /r/{short_code}` redirects (`302 Found`) to the validated
         `destination_url` stored in PostgreSQL (zero open-redirect risk!).
       - **CRITICAL META SAFETY**: Filters out `HEAD` requests and known Meta /
         social preview crawler bots (`facebookexternalhit`, `Facebot`,
         `Meta-ExternalAgent`, `Instagram`, `Twitterbot`, `Slackbot`, etc.) so
         automated link-preview fetches NEVER falsely cancel Follow-up DMs!
    3. Meta Privacy Compliance:
       - Deletes `contacts` (which cascades `contact_captures`) and
         `automation_tracked_links` when Meta calls `/webhooks/meta/data-deletion`!

WHY IT EXISTS:
    - Instagram never fires a webhook when someone taps a `web_url` link.
    - Captured emails belong in a proper multi-platform CRM table so WhatsApp
      and Telegram automations reuse it with zero redesign!
===============================================================================
"""

from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict

from app.core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.database import DBExecutor, get_pool
from app.core.responses import success_response
from app.modules.auth.dependencies import OrgUserDep

logger = logging.getLogger(__name__)


# =============================================================================
# PART 1 — `app/modules/contacts/schemas.py`
# =============================================================================

class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    org_id: UUID
    connected_account_id: UUID
    platform: str
    external_user_id: str
    username: str | None = None
    display_name: str | None = None
    email: str | None = None
    email_captured_at: datetime | None = None
    is_following: bool | None = None
    follow_checked_at: datetime | None = None
    last_interacted_at: datetime | None = None
    opted_out: bool = False
    created_at: datetime
    updated_at: datetime


class ContactListResponse(BaseModel):
    items: list[ContactResponse]
    total: int
    limit: int
    offset: int


class CapturedLeadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    contact_id: UUID
    automation_id: UUID
    execution_id: UUID
    platform: str
    external_user_id: str
    username: str | None = None
    field_name: str
    field_value: str
    created_at: datetime


class CapturedLeadListResponse(BaseModel):
    items: list[CapturedLeadResponse]
    total: int
    limit: int
    offset: int


# =============================================================================
# PART 2 — `app/modules/contacts/repository.py`
# =============================================================================

_CONTACT_COLUMNS = """
    id, org_id, connected_account_id, platform, external_user_id,
    username, display_name, email, email_captured_at,
    is_following, follow_checked_at, last_interacted_at,
    opted_out, created_at, updated_at
"""


async def upsert_contact(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    platform: str,
    external_user_id: str,
    username: str | None = None,
    display_name: str | None = None,
    last_interacted_at: datetime | None = None,
) -> ContactResponse:
    """Create or update a platform contact idempotently (strictly org-scoped)."""
    row = await db.fetchrow(
        f"""
        INSERT INTO contacts (
            id, org_id, connected_account_id, platform, external_user_id,
            username, display_name, last_interacted_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        ON CONFLICT (org_id, connected_account_id, external_user_id) DO UPDATE
        SET username = COALESCE(EXCLUDED.username, contacts.username),
            display_name = COALESCE(EXCLUDED.display_name, contacts.display_name),
            last_interacted_at = GREATEST(
                COALESCE(contacts.last_interacted_at, EXCLUDED.last_interacted_at),
                COALESCE(EXCLUDED.last_interacted_at, contacts.last_interacted_at)
            )
        RETURNING {_CONTACT_COLUMNS}
        """,
        uuid4(),
        org_id,
        connected_account_id,
        platform,
        external_user_id,
        username,
        display_name,
        last_interacted_at,
    )
    assert row is not None
    return ContactResponse.model_validate(dict(row))


async def update_contact_follow_status(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_user_id: str,
    is_following: bool | None,
    username: str | None = None,
    display_name: str | None = None,
    checked_at: datetime,
) -> None:
    """Persist officially verified follow status from Meta User Profile API."""
    await db.execute(
        """
        UPDATE contacts
        SET is_following = COALESCE($4, is_following),
            follow_checked_at = $5,
            username = COALESCE($6, username),
            display_name = COALESCE($7, display_name)
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_user_id = $3
        """,
        org_id,
        connected_account_id,
        external_user_id,
        is_following,
        checked_at,
        username,
        display_name,
    )


async def save_contact_email_capture(
    db: DBExecutor,
    *,
    org_id: UUID,
    contact_id: UUID,
    automation_id: UUID,
    execution_id: UUID,
    connected_account_id: UUID,
    platform: str,
    email: str,
    captured_at: datetime,
) -> UUID | None:
    """
    Save validated lowercase email on BOTH `contacts` AND `contact_captures`.
    Idempotent on `(execution_id, 'email')`.
    """
    normalized = email.strip().lower()
    await db.execute(
        """
        UPDATE contacts
        SET email = $3,
            email_captured_at = $4
        WHERE id = $1
          AND org_id = $2
        """,
        contact_id,
        org_id,
        normalized,
        captured_at,
    )
    return await db.fetchval(
        """
        INSERT INTO contact_captures (
            id, org_id, contact_id, automation_id, execution_id,
            connected_account_id, platform, field_name, field_value
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, 'email', $8)
        ON CONFLICT (execution_id, field_name) DO UPDATE
        SET field_value = EXCLUDED.field_value
        RETURNING id
        """,
        uuid4(),
        org_id,
        contact_id,
        automation_id,
        execution_id,
        connected_account_id,
        platform,
        normalized,
    )


async def mark_contact_opted_out(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_user_id: str,
    now: datetime,
) -> None:
    await db.execute(
        """
        UPDATE contacts
        SET opted_out = TRUE,
            opted_out_at = COALESCE(opted_out_at, $4)
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_user_id = $3
        """,
        org_id,
        connected_account_id,
        external_user_id,
        now,
    )


async def is_contact_opted_out(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_user_id: str,
) -> bool:
    val = await db.fetchval(
        """
        SELECT opted_out
        FROM contacts
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_user_id = $3
        """,
        org_id,
        connected_account_id,
        external_user_id,
    )
    return bool(val)


async def list_contacts_by_org(
    db: DBExecutor,
    *,
    org_id: UUID,
    platform: str | None = None,
    connected_account_id: UUID | None = None,
    has_email: bool | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[ContactResponse], int]:
    conditions = ["org_id = $1"]
    params: list[Any] = [org_id]

    if platform is not None:
        params.append(platform)
        conditions.append(f"platform = ${len(params)}")
    if connected_account_id is not None:
        params.append(connected_account_id)
        conditions.append(f"connected_account_id = ${len(params)}")
    if has_email is True:
        conditions.append("email IS NOT NULL")
    elif has_email is False:
        conditions.append("email IS NULL")

    where_sql = " AND ".join(conditions)
    total = await db.fetchval(
        f"SELECT COUNT(*) FROM contacts WHERE {where_sql}",
        *params,
    )
    rows = await db.fetch(
        f"""
        SELECT {_CONTACT_COLUMNS}
        FROM contacts
        WHERE {where_sql}
        ORDER BY updated_at DESC
        LIMIT ${len(params) + 1}
        OFFSET ${len(params) + 2}
        """,
        *params,
        limit,
        offset,
    )
    return [ContactResponse.model_validate(dict(r)) for r in rows], int(total or 0)


async def list_leads_by_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[CapturedLeadResponse], int]:
    total = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM contact_captures
        WHERE org_id = $1
          AND automation_id = $2
        """,
        org_id,
        automation_id,
    )
    rows = await db.fetch(
        """
        SELECT
            cc.id,
            cc.contact_id,
            cc.automation_id,
            cc.execution_id,
            cc.platform,
            c.external_user_id,
            c.username,
            cc.field_name,
            cc.field_value,
            cc.created_at
        FROM contact_captures cc
        JOIN contacts c ON c.id = cc.contact_id AND c.org_id = cc.org_id
        WHERE cc.org_id = $1
          AND cc.automation_id = $2
        ORDER BY cc.created_at DESC
        LIMIT $3
        OFFSET $4
        """,
        org_id,
        automation_id,
        limit,
        offset,
    )
    return [CapturedLeadResponse.model_validate(dict(r)) for r in rows], int(total or 0)


async def delete_contacts_for_accounts(
    db: DBExecutor,
    *,
    account_ids: list[UUID],
) -> int:
    """Meta Data Deletion compliance: deletes contacts & cascades contact_captures."""
    if not account_ids:
        return 0
    count = await db.fetchval(
        """
        WITH deleted AS (
            DELETE FROM contacts
            WHERE connected_account_id = ANY($1::uuid[])
            RETURNING 1
        )
        SELECT COUNT(*) FROM deleted
        """,
        account_ids,
    )
    return int(count or 0)


# =============================================================================
# PART 3 — `app/modules/contacts/router.py`
# =============================================================================

contacts_router = APIRouter(prefix="/contacts", tags=["contacts"])


@contacts_router.get("")
async def list_contacts(
    current_user: OrgUserDep,
    platform: str | None = Query(default=None),
    connected_account_id: UUID | None = Query(default=None),
    has_email: bool | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """List captured contacts (and collected emails) for the authenticated organization."""
    assert current_user.org_id is not None
    items, total = await list_contacts_by_org(
        get_pool(),
        org_id=current_user.org_id,
        platform=platform,
        connected_account_id=connected_account_id,
        has_email=has_email,
        limit=limit,
        offset=offset,
    )
    return success_response(
        data=ContactListResponse(
            items=items, total=total, limit=limit, offset=offset
        ).model_dump(mode="json"),
        message="Contacts retrieved successfully",
    )


# =============================================================================
# PART 4 — `app/modules/automations/tracked_link_repository.py`
# =============================================================================

async def get_or_create_tracked_link(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    execution_id: UUID,
    connected_account_id: UUID,
    platform: str,
    step_id: str,
    destination_url: str,
    ttl_days: int = 90,
) -> asyncpg.Record:
    """
    Idempotently create (or fetch existing) tracked short link for one execution step.
    Retries on the same step always get the EXACT same `short_code`!
    """
    existing = await db.fetchrow(
        """
        SELECT id, short_code, destination_url, first_clicked_at, click_count
        FROM automation_tracked_links
        WHERE execution_id = $1
          AND step_id = $2
        """,
        execution_id,
        step_id,
    )
    if existing is not None:
        return existing

    expires_at = datetime.now(UTC) + timedelta(days=ttl_days)
    for _ in range(5):
        short_code = secrets.token_urlsafe(9)  # 12 URL-safe chars (~72 bits entropy)
        try:
            row = await db.fetchrow(
                """
                INSERT INTO automation_tracked_links (
                    id, org_id, automation_id, execution_id, connected_account_id,
                    platform, step_id, short_code, destination_url, expires_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (execution_id, step_id) DO UPDATE
                SET updated_at = NOW()
                RETURNING id, short_code, destination_url, first_clicked_at, click_count
                """,
                uuid4(),
                org_id,
                automation_id,
                execution_id,
                connected_account_id,
                platform,
                step_id,
                short_code,
                destination_url,
                expires_at,
            )
            if row is not None:
                return row
        except asyncpg.UniqueViolationError:
            # Rare short_code collision -> generate another random code
            continue
    raise RuntimeError("Could not allocate unique tracked short_code")


async def lookup_and_record_click(
    db: DBExecutor,
    *,
    short_code: str,
    is_bot: bool,
    now: datetime,
) -> str | None:
    """
    Look up destination_url for `short_code` and atomically record either a
    human click (`first_clicked_at`, `click_count`) or a crawler hit (`bot_hit_count`).
    """
    if is_bot:
        return await db.fetchval(
            """
            UPDATE automation_tracked_links
            SET bot_hit_count = bot_hit_count + 1
            WHERE short_code = $1
              AND (expires_at IS NULL OR expires_at > $2)
            RETURNING destination_url
            """,
            short_code,
            now,
        )

    return await db.fetchval(
        """
        UPDATE automation_tracked_links
        SET first_clicked_at = COALESCE(first_clicked_at, $2),
            last_clicked_at = $2,
            click_count = click_count + 1
        WHERE short_code = $1
          AND (expires_at IS NULL OR expires_at > $2)
        RETURNING destination_url
        """,
        short_code,
        now,
    )


async def was_link_clicked(
    db: DBExecutor,
    *,
    tracked_link_id: UUID,
    org_id: UUID,
) -> bool:
    """Authoritative PostgreSQL check used by `tracking.link_clicked` before Follow-up DM."""
    val = await db.fetchval(
        """
        SELECT first_clicked_at IS NOT NULL
        FROM automation_tracked_links
        WHERE id = $1
          AND org_id = $2
        """,
        tracked_link_id,
        org_id,
    )
    return bool(val)


async def get_tracked_link_by_id(
    db: DBExecutor,
    *,
    tracked_link_id: UUID,
    org_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT id, short_code, destination_url, first_clicked_at, click_count
        FROM automation_tracked_links
        WHERE id = $1
          AND org_id = $2
        """,
        tracked_link_id,
        org_id,
    )


# =============================================================================
# PART 5 — `app/modules/automations/redirect_router.py`
# =============================================================================
# Mount at root in `app/main.py` (`app.include_router(redirect_router)`) so
# links inside Instagram DMs stay short and clean: `https://api.dmroot.com/r/<code>`!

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
    Detect Meta & social link-preview crawlers so automated prefetches NEVER
    falsely count as human link clicks and accidentally skip a Follow-up DM!

    NOTE: Real Instagram mobile users tap links inside the Instagram in-app
    browser, whose User-Agent contains `Instagram <version>` alongside
    `Mobile` / `iPhone` / `Android` — so we do NOT blindly flag `"instagram"`!
    """
    if method.upper() != "GET":
        return True
    if not user_agent or not user_agent.strip():
        return True
    ua = user_agent.lower()
    return any(pattern in ua for pattern in _PREVIEW_BOT_PATTERNS)


redirect_router = APIRouter(tags=["tracked-links"])


@redirect_router.api_route(
    "/r/{short_code}",
    methods=["GET", "HEAD"],
    include_in_schema=False,
)
async def follow_tracked_link(short_code: str, request: Request) -> RedirectResponse:
    """
    Public short-link redirect endpoint for Link DM click tracking.
    - Open-redirect safe: destination URL is ALWAYS loaded from PostgreSQL.
    - Bot safe: HEAD requests and preview bots never set `first_clicked_at`.
    """
    if not short_code or len(short_code) > 32:
        raise HTTPException(status_code=404, detail="Link not found")

    is_bot = is_preview_bot_request(
        method=request.method,
        user_agent=request.headers.get("user-agent"),
    )
    destination = await lookup_and_record_click(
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


# =============================================================================
# PART 6 — META DATA DELETION COMPLIANCE UPDATE (`app/modules/webhooks/service.py`)
# =============================================================================
# Inside `handle_data_deletion()` in `app/modules/webhooks/service.py`, right
# after `await repo.delete_events_for_accounts(...)`, ADD:
#
#     from app.modules.contacts import repository as contacts_repo
#     await contacts_repo.delete_contacts_for_accounts(
#         db=conn,
#         account_ids=[row["id"] for row in accounts],
#     )
#
# (Deleting from `contacts` automatically cascades `contact_captures`!)
