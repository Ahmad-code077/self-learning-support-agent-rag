"""Gorgias helpdesk: read tickets, post replies and internal notes, add tags."""

from __future__ import annotations

import html
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import httpx

from support_agent.config import Helpdesk, Secrets, require
from support_agent.integrations.http import new_client, request_json
from support_agent.models import InternalNote, Message, TicketContext

SERVICE = "gorgias"

_QUOTE_MARKERS = [
    re.compile(r"\bOn .{0,80}? wrote:", re.IGNORECASE),
    re.compile(r"-{2,}\s*Original Message\s*-{2,}", re.IGNORECASE),
    re.compile(r"\bFrom:\s*\S+@\S+", re.IGNORECASE),
    re.compile(
        r"\bSent:\s*(Mon|Tue|Wed|Thu|Fri|Sat|Sun|January|February|March|April|May|June|July"
        r"|August|September|October|November|December)",
        re.IGNORECASE,
    ),
    re.compile(r"_{5,}"),
]
_IMG_SRC = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.IGNORECASE)
_QUOTED_HTML = re.compile(r"<blockquote[^>]*>[\s\S]*?</blockquote>", re.IGNORECASE)


def strip_quoted_reply(text: str) -> str:
    """Cut an email body at the first quoted-history marker."""
    cut = min((m.start() for rx in _QUOTE_MARKERS if (m := rx.search(text))), default=None)
    return (text if cut is None else text[:cut]).strip()


def customer_image_urls(body_html: str) -> list[str]:
    cleaned = _QUOTED_HTML.sub("", body_html or "")
    return [url for url in _IMG_SRC.findall(cleaned) if "gorgias" in url]


class GorgiasClient:
    def __init__(
        self, secrets: Secrets, helpdesk: Helpdesk, client: httpx.AsyncClient | None = None
    ) -> None:
        domain = require(secrets.gorgias_domain, "GORGIAS_DOMAIN")
        self.base_url = f"https://{domain}.gorgias.com/api"
        self.ticket_url = f"https://{domain}.gorgias.com/app/ticket/{{ticket_id}}"
        self.helpdesk = helpdesk
        self._client = client or new_client(
            auth=(
                require(secrets.gorgias_email, "GORGIAS_EMAIL"),
                require(secrets.gorgias_api_key, "GORGIAS_API_KEY"),
            )
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def get_ticket_raw(self, ticket_id: int) -> dict[str, Any]:
        data: dict[str, Any] = await request_json(
            self._client, SERVICE, "GET", f"{self.base_url}/tickets/{ticket_id}"
        )
        return data

    async def iter_tickets(self, view_id: int | None = None) -> AsyncIterator[dict[str, Any]]:
        """Ticket summaries, most recently updated first."""
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100, "order_by": "updated_datetime:desc"}
            if view_id:
                params["view_id"] = view_id
            if cursor:
                params["cursor"] = cursor
            data = await request_json(
                self._client, SERVICE, "GET", f"{self.base_url}/tickets", params=params
            )
            for item in data.get("data", []):
                yield item
            cursor = (data.get("meta") or {}).get("next_cursor")
            if not cursor:
                return

    async def latest_customer_message_time(self, ticket_id: int) -> datetime | None:
        """Fresh read used to detect a new customer message that arrived mid-run."""
        data = await request_json(
            self._client,
            SERVICE,
            "GET",
            f"{self.base_url}/messages",
            params={"ticket_id": ticket_id, "limit": 30, "order_by": "created_datetime:desc"},
        )
        for msg in data.get("data", []):
            if msg.get("public") and not self._is_team(msg):
                return datetime.fromisoformat(msg["created_datetime"])
        return None

    async def post_reply(self, ticket: TicketContext, body_text: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "channel": ticket.channel or "email",
            "via": "api",
            "from_agent": True,
            "public": True,
            "body_text": body_text,
            "body_html": "<div>" + html.escape(body_text).replace("\n", "<br>") + "</div>",
            "source": {
                "type": ticket.channel or "email",
                "from": {
                    "name": self.helpdesk.agent_name,
                    "address": self.helpdesk.from_address,
                },
                "to": [{"name": ticket.customer_name, "address": ticket.customer_email}],
            },
        }
        if self.helpdesk.agent_user_id:
            payload["sender"] = {"id": self.helpdesk.agent_user_id}
        result: dict[str, Any] = await request_json(
            self._client,
            SERVICE,
            "POST",
            f"{self.base_url}/tickets/{ticket.ticket_id}/messages",
            json=payload,
        )
        return result

    async def post_internal_note(self, ticket_id: int, body_text: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "channel": "internal-note",
            "via": "api",
            "from_agent": True,
            "public": False,
            "body_text": body_text,
        }
        if self.helpdesk.agent_user_id:
            payload["sender"] = {"id": self.helpdesk.agent_user_id}
        result: dict[str, Any] = await request_json(
            self._client,
            SERVICE,
            "POST",
            f"{self.base_url}/tickets/{ticket_id}/messages",
            json=payload,
        )
        return result

    async def add_tags(self, ticket_id: int, tags: list[str]) -> None:
        if tags:
            await request_json(
                self._client,
                SERVICE,
                "POST",
                f"{self.base_url}/tickets/{ticket_id}/tags",
                json={"names": tags},
            )

    async def list_tags(self) -> list[str]:
        names: list[str] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = await request_json(
                self._client, SERVICE, "GET", f"{self.base_url}/tags", params=params
            )
            names += [t["name"] for t in data.get("data", []) if t.get("name")]
            cursor = (data.get("meta") or {}).get("next_cursor")
            if not cursor:
                return names

    # ------------------------------------------------------------ parsing

    def _is_team(self, msg: dict[str, Any]) -> bool:
        if msg.get("from_agent") is True:
            return True
        email = ((msg.get("sender") or {}).get("email") or "").lower()
        return any(email.endswith("@" + d.lower()) for d in self.helpdesk.team_email_domains)

    def parse_ticket(self, raw: dict[str, Any]) -> TicketContext:
        messages = sorted(raw.get("messages") or [], key=lambda m: m["created_datetime"])
        conversation: list[Message] = []
        notes: list[InternalNote] = []
        for msg in messages:
            sender = msg.get("sender") or {}
            text = strip_quoted_reply(msg.get("stripped_text") or msg.get("body_text") or "")
            created = datetime.fromisoformat(msg["created_datetime"])
            if not msg.get("public"):
                notes.append(
                    InternalNote(
                        author=sender.get("name") or "System", text=text, created_at=created
                    )
                )
                continue
            images = customer_image_urls(msg.get("body_html") or "")
            is_team = self._is_team(msg)
            conversation.append(
                Message(
                    role="agent" if is_team else "customer",
                    author=sender.get("name") or ("Agent" if is_team else "Customer"),
                    text=text,
                    created_at=created,
                    has_attachment=bool(msg.get("attachments")) or bool(images),
                    image_urls=images,
                )
            )
        customer = raw.get("customer") or raw.get("requester") or {}
        last_channel = messages[-1].get("channel") if messages else raw.get("channel")
        return TicketContext(
            ticket_id=int(raw["id"]),
            subject=raw.get("subject") or "",
            status=raw.get("status") or "",
            channel=last_channel or "email",
            customer_name=customer.get("name") or customer.get("firstname") or "there",
            customer_email=customer.get("email"),
            conversation=conversation,
            internal_notes=notes,
            existing_tags=[t["name"] for t in raw.get("tags") or [] if t.get("name")],
        )
