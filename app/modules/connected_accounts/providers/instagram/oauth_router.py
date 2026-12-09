"""
HTTP endpoints for connecting an Instagram account.

GET /api/v1/connected-accounts/instagram/authorize   admin only; returns the Meta URL
GET /api/v1/connected-accounts/instagram/callback    public: Meta redirects the browser here

The callback has no JWT. The one-time server-side state identifies the user
and organization. It always ends in a redirect to the frontend, with the
result in the query string (status, reason, connected) and never any token.

NOTE: the callback URL carries the OAuth ``code`` and ``state`` in its query
string. Make sure your request-logging middleware does not log query strings
for this path.
"""

from http.client import HTTPException
from urllib.parse import urlencode

from fastapi import APIRouter, Query
from fastapi.responses import RedirectResponse

from app.core.config import settings
from app.core.exceptions import LoginSetupUnavailable
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.auth.dependencies import CurrentUserDep
from app.modules.connected_accounts.providers.instagram import oauth_service
from app.modules.connected_accounts.providers.instagram.oauth_schema import (
    AuthorizeResponse,
)

router = APIRouter(
    prefix="/connected-accounts/instagram",
    tags=["connected-accounts"],
)


@router.get("/authorize", response_model=AuthorizeResponse)
async def authorize(
    current_user: CurrentUserDep,
    login_setup: InstagramLoginSetup, 
) -> AuthorizeResponse:
    try:
        url = await oauth_service.start_connect(
            user_id=current_user.id,
            org_id=current_user.org_id,
            login_setup=login_setup,
        )
    except oauth_service.LoginSetupUnavailable as exc:
        raise LoginSetupUnavailable(
            status_code=exc.status_code,
            public_message=exc.public_message,
        )
    return AuthorizeResponse(authorization_url=url)



@router.get("/callback", include_in_schema=False)
async def callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None)
) -> RedirectResponse:

    outcome = await oauth_service.complete_connect(
        state=state,
        code=code,
        error=error,
    )

    params: dict[str, str] = {"status": outcome.status}
    if outcome.reason:
        params['reason'] = outcome.reason
    if outcome.connected:
        params['connected'] = str(outcome.connected)
    if outcome.failed:
        params['failed'] = str(outcome.failed)

    base = settings.frontend_connect_result_url
    separator = "&" if "?" in base else "?"
    return RedirectResponse(
        url=f"{base}{separator}{urlencode(params)}",
        status_code=302,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
