"""Build the clients the pipeline needs. Optional tools stay off until their keys are set."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from support_agent import tracing
from support_agent.config import ConfigError, Settings, require
from support_agent.integrations.clickup import ClickUpClient
from support_agent.integrations.fedex import FedExClient
from support_agent.integrations.floship import FloshipClient
from support_agent.integrations.gorgias import GorgiasClient
from support_agent.integrations.serpapi import SerpApiClient
from support_agent.integrations.shopify import ShopifyClient
from support_agent.knowledge.store import Store
from support_agent.llm import LLM
from support_agent.logging import get_logger

log = get_logger(__name__)


@dataclass
class Services:
    settings: Settings
    llm: LLM
    store: Store
    gorgias: GorgiasClient
    shopify: ShopifyClient | None
    fedex: FedExClient | None
    floship: FloshipClient | None
    serpapi: SerpApiClient | None
    clickup: ClickUpClient | None


def _optional(name: str, factory: Any) -> Any:
    try:
        return factory()
    except ConfigError as exc:
        log.info("integration.disabled", integration=name, reason=str(exc))
        return None


@asynccontextmanager
async def build_services(settings: Settings) -> AsyncIterator[Services]:
    s = settings.secrets
    tracing.configure(
        s.langfuse_public_key,
        s.langfuse_secret_key.get_secret_value() if s.langfuse_secret_key else None,
        s.langfuse_base_url,
    )
    store = Store(require(s.database_url, "DATABASE_URL"))
    await store.open()
    services = Services(
        settings=settings,
        llm=LLM(s, settings.app.models),
        store=store,
        gorgias=GorgiasClient(
            s,
            settings.app.helpdesk,
            requests_per_20s=settings.app.safety.helpdesk_requests_per_20s,
        ),
        shopify=_optional("shopify", lambda: ShopifyClient(s)),
        fedex=_optional("fedex", lambda: FedExClient(s)),
        floship=_optional("floship", lambda: FloshipClient(s)),
        serpapi=_optional("serpapi", lambda: SerpApiClient(s)),
        clickup=_optional("clickup", lambda: ClickUpClient(s)),
    )
    try:
        yield services
    finally:
        for client in (
            services.gorgias,
            services.shopify,
            services.fedex,
            services.floship,
            services.serpapi,
            services.clickup,
        ):
            if client is not None:
                await client.aclose()
        await store.close()
