"""Public endpoints called by Meta (no JWT; authenticity comes from signatures).

GET  /api/v1/webhooks/instagram                      subscription verification
POST /api/v1/webhooks/instagram                      event delivery
POST /api/v1/webhooks/meta/deauthorize               user removed the app
POST /api/v1/webhooks/meta/data-deletion             user asked for data deletion
GET  /api/v1/webhooks/meta/data-deletion/status/{code}   status page for the user
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.core.config import settings
from app.integrations.meta import meta_constants as c
from app.modules.webhooks import service

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


async def _read_body(request: Request) -> bytes:
    """Read the RAW body (the signature covers exact bytes), with a size cap."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > c.MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    body = await request.body()
    if len(body) > c.MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    return body


@router.get("/instagram")
async def verify_subscription(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    expected = settings.meta_webhook_verify_token
    if (
        hub_mode != "subscribe"
        or expected is None
        or not expected.get_secret_value()
        or not hmac.compare_digest(
            (hub_verify_token or "").encode(), expected.get_secret_value().encode()
        )
    ):
        raise HTTPException(status_code=403, detail="Verification failed")
    return PlainTextResponse(hub_challenge or "")


@router.post("/instagram")
async def receive_instagram(request: Request) -> PlainTextResponse:
    body = await _read_body(request)
    try:
        await service.handle_instagram_webhook(
            body, request.headers.get(c.WEBHOOK_SIGNATURE_HEADER)
        )
    except service.InvalidWebhookSignature:
        raise HTTPException(status_code=403, detail="Invalid signature")
    except service.MalformedWebhook:
        raise HTTPException(status_code=400, detail="Malformed payload")
    return PlainTextResponse("EVENT_RECEIVED")


@router.post("/meta/deauthorize")
async def deauthorize(request: Request) -> dict[str, str]:
    body = await _read_body(request)
    try:
        await service.handle_deauthorize(body)
    except service.InvalidSignedRequest:
        raise HTTPException(status_code=403, detail="Invalid signed request")
    return {"status": "ok"}


@router.post("/meta/data-deletion")
async def data_deletion(request: Request) -> dict[str, str]:
    body = await _read_body(request)
    try:
        code = await service.handle_data_deletion(body)
    except service.InvalidSignedRequest:
        raise HTTPException(status_code=403, detail="Invalid signed request")

    base = settings.public_api_base_url.rstrip("/") or str(request.base_url).rstrip("/")
    status_url = (
        f"{base}{settings.api_prefix}/webhooks/meta/data-deletion/status/{code}"
    )
    # Meta requires exactly these two fields.
    return {"url": status_url, "confirmation_code": code}


@router.get("/meta/data-deletion/status/{code}")
async def data_deletion_status(code: str) -> dict:
    result = await service.get_deletion_status(code)
    if result is None:
        raise HTTPException(status_code=404, detail="Unknown confirmation code")
    return result
