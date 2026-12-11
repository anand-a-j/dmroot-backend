"""
Meta signature checks, shared by every Meta product (Instagram, WhatsApp).

- Webhook payloads: ``X-Hub-Signature-256: sha256=<hex>``, HMAC-SHA256 of the
  RAW request body keyed with the app secret.
- Deauthorize / data-deletion callbacks: a ``signed_request`` form field
  (``<signature>.<payload>``, both base64url).

All comparisons are constant-time. Several secrets can be tried because it is
not yet confirmed whether Instagram Login webhooks are signed with the Meta
app secret or the Instagram app secret.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Iterable
from typing import Any

from app.integrations.meta import meta_constants as c


def verify_signature(
    raw_body: bytes,
    header_value: str | None,
    secrets: Iterable[str],
) -> bool:
    """True if ``header_value`` is a valid signature of ``raw_body`` for any secret."""

    if not header_value or not header_value.startswith(c.WEBHOOK_SIGNATURE_PREFIX):
        return False
    provided = header_value[len(c.WEBHOOK_SIGNATURE_PREFIX) :].strip().lower().encode()
    valid = False
    for secret in secrets:
        excepted = (
            hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest().encode()
        )
        # Check every secret (no early exit) so timing does not reveal which matched.
        valid = hmac.compare_digest(excepted, provided) or valid
    return valid


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def parse_signed_request(
    signed_request: str, secrets: Iterable[str]
) -> dict[str, Any] | None:
    """Return the payload of a valid ``signed_request``, or None if invalid."""
    try:
        encoded_signature, encoded_payload = signed_request.split(".", 1)
        signature = _b64url_decode(encoded_signature)
        payload = json.loads(_b64url_decode(encoded_payload))
    except (ValueError, binascii.Error):
        return None
    if not isinstance(payload, dict):
        return None
    if str(payload.get("algorithm", "")).upper() != "HMAC-SHA256":
        return None

    valid = False
    for secret in secrets:
        expected = hmac.new(
            secret.encode(), encoded_payload.encode(), hashlib.sha256
        ).digest()
        valid = hmac.compare_digest(expected, signature) or valid
    return payload if valid else None
