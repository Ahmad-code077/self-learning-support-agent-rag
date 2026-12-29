"""Webhook server. Point a Gorgias HTTP integration at POST /webhooks/gorgias?token=..."""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request

from support_agent.config import Safety, get_settings
from support_agent.logging import configure_logging, get_logger
from support_agent.pipeline.orchestrator import process_ticket
from support_agent.services import Services, build_services

log = get_logger(__name__)


class WebhookGuard:
    """Per-client rate limit, one run per ticket at a time, and a cap on concurrent runs."""

    def __init__(self, safety: Safety) -> None:
        self.per_minute = safety.webhook_requests_per_minute
        self.max_body = safety.webhook_max_body_bytes
        self._hits: defaultdict[str, deque[float]] = defaultdict(deque)
        self._in_flight: set[int] = set()
        self._slots = asyncio.Semaphore(safety.max_concurrent_tickets)

    def allow(self, client: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        hits = self._hits[client]
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if len(hits) >= self.per_minute:
            return False
        hits.append(now)
        return True

    def claim(self, ticket_id: int) -> bool:
        if ticket_id in self._in_flight:
            return False
        self._in_flight.add(ticket_id)
        return True

    async def run(self, services: Services, ticket_id: int, dry_run: bool) -> None:
        try:
            async with self._slots:
                await process_ticket(services, ticket_id, dry_run=dry_run)
        finally:
            self._in_flight.discard(ticket_id)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.secrets.log_level, settings.secrets.log_format)
    async with build_services(settings) as services:
        app.state.services = services
        app.state.guard = WebhookGuard(settings.app.safety)
        log.info("server.ready", dry_run=settings.secrets.dry_run)
        yield


app = FastAPI(title="Self-learning support agent", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/gorgias", status_code=202)
async def gorgias_webhook(
    request: Request,
    background: BackgroundTasks,
    token: str = Query(default=""),
) -> dict[str, Any]:
    settings = get_settings()
    guard: WebhookGuard = request.app.state.guard
    client = request.client.host if request.client else "unknown"

    if not guard.allow(client):
        raise HTTPException(status_code=429, detail="too many requests")
    expected = settings.secrets.webhook_secret
    if expected is None or not hmac.compare_digest(token, expected.get_secret_value()):
        raise HTTPException(status_code=401, detail="invalid token")

    declared = int(request.headers.get("content-length") or 0)
    if declared > guard.max_body:
        raise HTTPException(status_code=413, detail="body too large")
    raw = await request.body()
    if len(raw) > guard.max_body:
        raise HTTPException(status_code=413, detail="body too large")
    try:
        body = json.loads(raw or b"{}")
        ticket_id = int(body.get("ticket_id") or (body.get("ticket") or {}).get("id") or 0)
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail="invalid body") from exc
    if ticket_id <= 0:
        raise HTTPException(status_code=422, detail="ticket_id missing")

    if not guard.claim(ticket_id):
        log.info("webhook.duplicate", ticket_id=ticket_id)
        return {"accepted": False, "ticket_id": ticket_id, "reason": "already processing"}

    background.add_task(guard.run, request.app.state.services, ticket_id, settings.secrets.dry_run)
    return {"accepted": True, "ticket_id": ticket_id}
