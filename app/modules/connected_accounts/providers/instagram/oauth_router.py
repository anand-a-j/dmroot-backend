"""
HTTP endpoints for connecting an Instagram account.

GET /api/v1/connected-accounts/instagram/authorize   admin + ig.accounts entitlement; returns Meta URL
GET /api/v1/connected-accounts/instagram/callback    public: Meta redirects the browser here
"""

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse

from app.core.config import settings
from app.core.exceptions import AppException, LoginSetupUnavailable
from app.core.responses import success_response
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.auth.dependencies import AdminUserDep
from app.modules.connected_accounts.providers.instagram import oauth_service
from app.modules.connected_accounts.providers.instagram.oauth_schema import (
    AuthorizeResponse,
)
from app.modules.entitlements.dependencies import require_feature
from app.modules.users.schemas import CurrentUser

router = APIRouter(
    prefix="/connected-accounts/instagram",
    tags=["connected-accounts"],
)


@router.get("/authorize")
async def authorize(
    current_user: AdminUserDep,
    _entitled: Annotated[CurrentUser, Depends(require_feature("ig.accounts"))],
    login_setup: InstagramLoginSetup | None = Query(default=None),
) -> dict:
    try:
        url = await oauth_service.start_connect(
            user_id=current_user.id,
            org_id=current_user.org_id,
            login_setup=login_setup,
        )
    except LoginSetupUnavailable as exc:
        raise AppException(
            message=exc.public_message,
            code="LOGIN_SETUP_UNAVAILABLE",
            status_code=exc.status_code,
        ) from None
    result = AuthorizeResponse(authorization_url=url)
    return success_response(
        data=result.model_dump(mode="json"),
        message="Instagram authorization URL generated",
    )


@router.get("/callback", include_in_schema=False)
async def callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    outcome = await oauth_service.complete_connect(
        state=state,
        code=code,
        error=error,
    )

    params: dict[str, str] = {"status": outcome.status}
    if outcome.reason:
        params["reason"] = outcome.reason
    if outcome.connected:
        params["connected"] = str(outcome.connected)
    if outcome.failed:
        params["failed"] = str(outcome.failed)

    base = settings.frontend_connect_result_url
    separator = "&" if "?" in base else "?"
    return RedirectResponse(
        url=f"{base}{separator}{urlencode(params)}",
        status_code=302,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
