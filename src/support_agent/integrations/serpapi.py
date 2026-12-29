"""SerpAPI Google search: raw text about a device, for the fit check to extract dimensions from."""

from __future__ import annotations

from typing import Any

import httpx

from support_agent.config import Secrets, require
from support_agent.integrations.http import new_client, request_json

SERVICE = "serpapi"
URL = "https://serpapi.com/search.json"


def search_text(payload: dict[str, Any], max_chars: int = 6000) -> str:
    """Flatten the useful parts of a Google result page into plain text."""
    parts: list[str] = []
    overview = payload.get("ai_overview") or {}
    for block in overview.get("text_blocks") or []:
        if block.get("snippet"):
            parts.append(block["snippet"])
        parts += [i.get("snippet", "") for i in block.get("list") or [] if i.get("snippet")]
    answer = payload.get("answer_box") or {}
    parts += [str(answer[k]) for k in ("answer", "snippet") if answer.get(k)]
    for result in (payload.get("organic_results") or [])[:6]:
        parts.append(f"{result.get('title', '')}: {result.get('snippet', '')}")
    return "\n".join(p for p in parts if p).strip()[:max_chars]


class SerpApiClient:
    def __init__(self, secrets: Secrets, client: httpx.AsyncClient | None = None) -> None:
        self._key = require(secrets.serpapi_api_key, "SERPAPI_API_KEY")
        self._client = client or new_client()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def device_specs(self, device_model: str) -> str:
        data = await request_json(
            self._client,
            SERVICE,
            "GET",
            URL,
            params={
                "engine": "google",
                "q": f"{device_model} dimensions width depth thickness inches",
                "api_key": self._key,
            },
        )
        return search_text(data)
