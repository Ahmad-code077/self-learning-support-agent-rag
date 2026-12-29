"""ClickUp chat: alert the team when a ticket needs a person."""

from __future__ import annotations

import httpx

from support_agent.config import Secrets, require
from support_agent.integrations.http import new_client, request_json

SERVICE = "clickup"


class ClickUpClient:
    def __init__(self, secrets: Secrets, client: httpx.AsyncClient | None = None) -> None:
        workspace = require(secrets.clickup_workspace_id, "CLICKUP_WORKSPACE_ID")
        channel = require(secrets.clickup_channel_id, "CLICKUP_CHANNEL_ID")
        self.url = f"https://api.clickup.com/api/v3/workspaces/{workspace}/chat/channels/{channel}/messages"
        self._client = client or new_client(
            headers={"Authorization": require(secrets.clickup_api_token, "CLICKUP_API_TOKEN")}
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def alert_human(self, ticket_url: str, reason: str, summary: str) -> None:
        content = (
            "## Manual review needed\n\n"
            f"**Why:** {reason}\n\n"
            f"**Summary:** {summary}\n\n"
            f"**Ticket:** {ticket_url}"
        )
        await request_json(
            self._client,
            SERVICE,
            "POST",
            self.url,
            json={"type": "message", "content": content, "content_format": "text/md"},
        )
