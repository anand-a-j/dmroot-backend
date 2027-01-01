"""
Typed errors for Meta Graph and Instagram API calls.

Messages never include access tokens, URLs or request bodies, so they are
safe to log. ``retryable`` tells callers whether a retry can help.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.integrations.meta import meta_constants as c


class MetaApiError(Exception):
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: int | None = None,
        subcode: int | None = None,
        fbtrace_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message[:300]
        self.status_code = status_code
        self.code = code
        self.subcode = subcode
        self.fbtrace_id = fbtrace_id
        self.retry_after = retry_after

    def __str__(self) -> str:
        details = ", ".join(
            f"{name}={value}"
            for name, value in (
                ("http", self.status_code),
                ("code", self.code),
                ("subcode", self.subcode),
                ("trace", self.fbtrace_id),
            )
            if value is not None
        )
        return f"{self.message} ({details})" if details else self.message


class MetaTransportError(MetaApiError):
    """Network failure or timeout before a response arrived."""

    retryable = True


class MetaTransientError(MetaApiError):
    """Meta-side temporary failure (5xx or flagged transient)."""

    retryable = True


class MetaRateLimitError(MetaApiError):
    """Rate limited. ``retry_after`` carries the suggested delay in seconds."""


class MetaAuthError(MetaApiError):
    """Token invalid, expired or revoked (code 190). Mark the account expired."""


class MetaPermissionError(MetaApiError):
    """Missing or revoked permission. Not retryable."""


class MetaUserConsentRequiredError(MetaApiError):
    """User has not granted messaging profile consent yet (Graph error code 230)."""


class MetaWindowClosedError(MetaApiError):
    """Outside the messaging window (code 10 / subcode 2534022)."""


class MetaOwnerDisabledError(MetaApiError):
    """The account owner disabled message access (code 200 / subcode 2534041)."""


class MetaInvalidRequestError(MetaApiError):
    """Bad request (parameters, ids, text). Not retryable."""


class MetaOAuthError(MetaApiError):
    """OAuth code exchange failed (code invalid, already used or expired)."""


class MetaMissingPermissionsError(MetaApiError):
    """The user did not grant every permission we require."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__("Required permissions were not granted")
        self.missing = missing


class MetaNoAccountsError(MetaApiError):
    """Authorization succeeded but no Instagram account is attached to it."""


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _retry_after(headers: Mapping[str, str]) -> float | None:
    raw = headers.get("retry-after")
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def build_error(
    status_code: int, body: Any, headers: Mapping[str, str]
) -> MetaApiError | None:
    """Return a typed error for a failed response, or None when it succeeded."""
    graph_error = body.get("error") if isinstance(body, dict) else None
    graph_error = graph_error if isinstance(graph_error, dict) else None
    oauth_style = isinstance(body, dict) and (
        "error_message" in body or "error_type" in body
    )

    if status_code < 400 and graph_error is None and not oauth_style:
        return None

    code: int | None = None
    subcode: int | None = None
    trace: str | None = None
    is_transient = False
    message = "Meta API error"

    if graph_error is not None:
        message = str(graph_error.get("message") or message)
        code = _as_int(graph_error.get("code"))
        subcode = _as_int(graph_error.get("error_subcode"))
        trace = graph_error.get("fbtrace_id")
        is_transient = bool(graph_error.get("is_transient"))
    elif oauth_style:
        message = str(body.get("error_message") or "Meta OAuth error")

    kw: dict[str, Any] = {
        "status_code": status_code,
        "code": code,
        "subcode": subcode,
        "fbtrace_id": trace,
        "retry_after": _retry_after(headers),
    }

    # Instagram OAuth endpoints reply with {"error_type", "error_message", "code"}
    # where "code" is the HTTP status, so it must not be read as a Graph code.
    if graph_error is None and oauth_style:
        kw["code"] = None
        if status_code >= 500:
            return MetaTransientError(message, **kw)
        return MetaOAuthError(message, **kw)

    if code == c.ERROR_CODE_TOKEN_INVALID:
        return MetaAuthError(message, **kw)

    if status_code == 429 or code in c.RATE_LIMIT_ERROR_CODES:
        kw["retry_after"] = kw["retry_after"] or float(
            c.DEFAULT_RATE_LIMIT_RETRY_SECONDS
        )
        return MetaRateLimitError(message, **kw)

    if (
        code == c.ERROR_CODE_PERMISSION
        and subcode in c.SUBCODE_OUTSIDE_WINDOW_CODES
    ):
        return MetaWindowClosedError(message, **kw)

    if code == c.ERROR_CODE_OWNER_DISABLED and subcode == c.SUBCODE_OWNER_DISABLED_DMS:
        return MetaOwnerDisabledError(message, **kw)

    if code == c.ERROR_CODE_USER_CONSENT_REQUIRED:
        return MetaUserConsentRequiredError(message, **kw)

    low, high = c.PERMISSION_ERROR_RANGE
    if code == c.ERROR_CODE_PERMISSION or (code is not None and low <= code <= high):
        return MetaPermissionError(message, **kw)

    if is_transient or code in c.TRANSIENT_ERROR_CODES or status_code >= 500:
        return MetaTransientError(message, **kw)

    return MetaInvalidRequestError(message, **kw)
