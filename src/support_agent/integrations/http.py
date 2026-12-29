"""Shared HTTP client with retries for rate limits, server errors and timeouts."""

from __future__ import annotations

from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=10.0)


class IntegrationError(RuntimeError):
    """A third-party API returned an error the pipeline should report, not crash on."""

    def __init__(self, service: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{service}: {message}")
        self.service = service
        self.status = status


def _retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


async def request_json(
    client: httpx.AsyncClient,
    service: str,
    method: str,
    url: str,
    *,
    attempts: int = 3,
    **kwargs: Any,
) -> Any:
    """Send a request, retrying transient failures, and return the decoded JSON body."""
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential_jitter(initial=1, max=10),
        retry=retry_if_exception(_retryable),
        reraise=True,
    ):
        with attempt:
            response = await client.request(method, url, **kwargs)
            response.raise_for_status()
    try:
        return response.json() if response.content else {}
    except ValueError as exc:
        raise IntegrationError(service, "response was not JSON", response.status_code) from exc


def new_client(**kwargs: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, **kwargs)
