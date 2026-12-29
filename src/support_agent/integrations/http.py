"""Shared HTTP client with retries for rate limits, server errors and timeouts."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
MAX_RETRY_AFTER_SECONDS = 60.0


class RateLimiter:
    """Sliding-window limit on outgoing calls, shared by every request of one client."""

    def __init__(self, max_calls: int, per_seconds: float) -> None:
        self.max_calls = max_calls
        self.per_seconds = per_seconds
        self._calls: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._calls and now - self._calls[0] >= self.per_seconds:
                    self._calls.popleft()
                if len(self._calls) < self.max_calls:
                    self._calls.append(now)
                    return
                await asyncio.sleep(self.per_seconds - (now - self._calls[0]))


class IntegrationError(RuntimeError):
    """A third-party API returned an error the pipeline should report, not crash on."""

    def __init__(self, service: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{service}: {message}")
        self.service = service
        self.status = status


_backoff = wait_exponential_jitter(initial=1, max=10)


def _wait(state: RetryCallState) -> float:
    """Honour the server's Retry-After on 429, otherwise back off exponentially."""
    exc = state.outcome.exception() if state.outcome else None
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        header = exc.response.headers.get("retry-after", "")
        try:
            return min(float(header), MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    return float(_backoff(state))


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
    limiter: RateLimiter | None = None,
    **kwargs: Any,
) -> Any:
    """Send a request, retrying transient failures, and return the decoded JSON body."""
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=_wait,
        retry=retry_if_exception(_retryable),
        reraise=True,
    ):
        with attempt:
            if limiter:
                await limiter.acquire()
            response = await client.request(method, url, **kwargs)
            response.raise_for_status()
    try:
        return response.json() if response.content else {}
    except ValueError as exc:
        raise IntegrationError(service, "response was not JSON", response.status_code) from exc


def new_client(**kwargs: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, **kwargs)
