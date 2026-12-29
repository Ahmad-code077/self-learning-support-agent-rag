"""Webhook server. Point a Gorgias HTTP integration at POST /webhooks/gorgias?token=..."""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request

from support_agent.config import get_settings
from support_agent.logging import configure_logging, get_logger
from support_agent.pipeline.orchestrator import process_ticket
from support_agent.services import build_services

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.secrets.log_level, settings.secrets.log_format)
    async with build_services(settings) as services:
        app.state.services = services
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
    expected = settings.secrets.webhook_secret
    if expected is None or not hmac.compare_digest(token, expected.get_secret_value()):
        raise HTTPException(status_code=401, detail="invalid token")

    body = await request.json()
    ticket_id = body.get("ticket_id") or (body.get("ticket") or {}).get("id")
    if not ticket_id:
        raise HTTPException(status_code=422, detail="ticket_id missing")

    background.add_task(
        process_ticket,
        request.app.state.services,
        int(ticket_id),
        dry_run=settings.secrets.dry_run,
    )
    return {"accepted": True, "ticket_id": int(ticket_id)}
