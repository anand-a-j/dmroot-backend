"""
One place for HTTP calls to Meta's Graph endpoints.

- Single shared httpx client with explicit timeouts.
- Access tokens go in the Authorization header whenever the endpoint allows it.
  A few OAuth endpoints require tokens or secrets as parameters; URLs and
  parameters are never logged here, and httpx request logging is lowered to
  WARNING in app/core/logging.py.
- No automatic retries: callers (Celery tasks) decide, using ``retryable``.
- The client is bound to the event loop it was created in. Celery workers use
  one persistent loop per process (see app/workers/runtime.py), so this is safe.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import (
    MetaInvalidRequestError,
    MetaTransportError,
    build_error,
)

_client: httpx.AsyncClient | None = None

_USAGE_HEADERS = ("x-app-usage", "x-business-use-case-usage")
_USAGE_KEYS = ("call_count", "total_cputime", "total_time")


@dataclass(frozen=True, slots=True)
class GraphResponse:
    data: dict[str, Any]
    usage_percent: int | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                c.HTTP_TIMEOUT_SECONDS, connect=c.HTTP_CONNECT_TIMEOUT_SECONDS
            ),
            limits=httpx.Limits(max_connections=20),
            follow_redirects=False,
        )
    return _client


async def close_http_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


def _iter_usage_numbers(node: Any) -> Iterator[int]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _USAGE_KEYS and isinstance(value, (int, float)):
                yield int(value)
            else:
                yield from _iter_usage_numbers(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_usage_numbers(item)


def _extract_usage_percent(headers: Mapping[str, str]) -> int | None:
    """Highest usage figure Meta reports (header names to be confirmed in Stage 5 testing)."""
    best: int | None = None
    for name in _USAGE_HEADERS:
        raw = headers.get(name)
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        for value in _iter_usage_numbers(parsed):
            best = value if best is None else max(best, value)
    return best


async def graph_request(
    method: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    data: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    access_token: str | None = None,
) -> GraphResponse:
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else None
    try:
        response = await _get_client().request(
            method=method,
            url=url,
            params=params,
            data=data,
            json=json_body,
            headers=headers,
        )
    except httpx.TimeoutException:
        raise MetaTransportError("Request to Meta timed out") from None
    except httpx.HTTPError:
        # `from None`: httpx errors can embed the request URL.
        raise MetaTransportError("Could not reach Meta") from None

    try:
        body: Any = response.json()

    except ValueError:
        body = None

    error = build_error(
        status_code=response.status_code, body=body, headers=response.headers
    )
    if error is not None:
        raise error
    if not isinstance(body, dict):
        raise MetaInvalidRequestError(
            "Unexpected response from Meta",
            status_code=response.status_code,
        )
    return GraphResponse(body, _extract_usage_percent(response.headers))
