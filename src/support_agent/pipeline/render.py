"""Turn ticket and retrieval data into the plain-text blocks the prompts read."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

from support_agent.guardrails import clip, untrusted
from support_agent.models import KnowledgeHit, Lesson, Order, TicketContext


def today(timezone: str) -> str:
    return datetime.now(ZoneInfo(timezone)).strftime("%A, %B %-d, %Y")


def conversation(ticket: TicketContext) -> str:
    if not ticket.conversation:
        return "No conversation."
    lines = []
    for m in ticket.conversation:
        attach = " [attachment]" if m.has_attachment else ""
        lines.append(
            f"[{m.created_at:%Y-%m-%d %H:%M}] {m.role.upper()} ({m.author}){attach}:\n"
            f"{clip(m.text, 3000)}"
        )
    return untrusted("conversation", "\n\n".join(lines))


def internal_notes(ticket: TicketContext) -> str:
    if not ticket.internal_notes:
        return "No internal notes."
    return untrusted(
        "internal_notes",
        "\n".join(
            f"[{n.created_at:%Y-%m-%d}] {n.author}: {clip(n.text, 2000)}"
            for n in ticket.internal_notes
        ),
    )


def orders(items: list[Order]) -> str:
    if not items:
        return "No orders found for this customer."
    return json.dumps(
        [o.model_dump(mode="json", exclude_none=True) for o in items], indent=1, default=str
    )


def hits(title: str, items: list[KnowledgeHit]) -> str:
    if not items:
        return f"{title}: none found."
    body = "\n\n".join(
        f"- [{h.category or 'general'}] {h.title or ''} (match {h.similarity:.2f})\n{h.content}"
        for h in items
    )
    return f"{title}:\n{untrusted('retrieved', body)}"


def lessons(items: list[Lesson]) -> str:
    if not items:
        return "LESSONS FROM TEAM REPLIES: none."
    body = "\n".join(
        f"- When {item.situation} → {item.lesson}"
        + (f"\n  Example: {item.example_reply}" if item.example_reply else "")
        for item in items
    )
    return f"LESSONS FROM TEAM REPLIES:\n{body}"


def ticket_header(ticket: TicketContext, timezone: str) -> str:
    latest = ticket.latest_customer_message
    return (
        f"Today's date: {today(timezone)}\n"
        f"Ticket: {ticket.ticket_id} | Channel: {ticket.channel} | Status: {ticket.status}\n"
        f"Subject: {ticket.subject}\n"
        f"Customer: {ticket.customer_name}\n\n"
        "LATEST CUSTOMER MESSAGE:\n"
        + untrusted("customer", clip(latest.text) if latest else "(none)")
        + "\n"
        f"Latest message has images: {bool(latest and latest.image_urls)}\n"
    )
