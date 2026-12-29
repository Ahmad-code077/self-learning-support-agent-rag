"""Turn resolved helpdesk tickets into `past_ticket` chunks: fetch, clean, mask, chunk, embed."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from support_agent.config import Helpdesk
from support_agent.logging import get_logger
from support_agent.models import TicketContext
from support_agent.privacy import mask_pii
from support_agent.services import Services

log = get_logger(__name__)

SOURCE = "helpdesk-tickets"
MAX_CHUNK_CHARS = 1600
EMBED_BATCH = 64


@dataclass
class SyncReport:
    scanned: int = 0
    ingested: int = 0
    chunks: int = 0
    skipped_existing: int = 0
    skipped_unusable: int = 0
    errors: list[str] = field(default_factory=list)


def ticket_to_turns(ticket: TicketContext, helpdesk: Helpdesk) -> list[str]:
    """Customer and human-agent turns, minus auto-replies, with personal data masked."""
    markers = [m.lower() for m in helpdesk.auto_reply_markers]
    turns = []
    for m in ticket.conversation:
        text = m.text.strip()
        if not text or any(marker in text.lower() for marker in markers):
            continue
        speaker = "Customer" if m.role == "customer" else "Agent"
        turns.append(f"{speaker}: {mask_pii(text)}")
    return turns


def is_usable(turns: list[str]) -> bool:
    """A useful example has at least one customer question and one agent answer."""
    return any(t.startswith("Customer:") for t in turns) and any(
        t.startswith("Agent:") for t in turns
    )


def chunk_turns(subject: str, turns: list[str], max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Group whole turns into chunks; every chunk repeats the subject for context."""
    header = f"Subject: {mask_pii(subject)}\n"
    chunks: list[str] = []
    current = header
    for turn in turns:
        turn = turn[: max_chars - len(header)]
        if len(current) + len(turn) + 1 > max_chars and current != header:
            chunks.append(current.strip())
            current = header
        current += turn + "\n"
    if current != header:
        chunks.append(current.strip())
    return chunks


async def sync_tickets(
    svc: Services, *, limit: int, since_days: int, view_id: int | None
) -> SyncReport:
    report = SyncReport()
    helpdesk = svc.settings.app.helpdesk
    cutoff = datetime.now(UTC) - timedelta(days=since_days)
    pending: list[dict[str, Any]] = []

    async for summary in svc.gorgias.iter_tickets(view_id=view_id):
        if report.ingested >= limit:
            break
        updated = datetime.fromisoformat(summary["updated_datetime"])
        if updated < cutoff:
            break
        if summary.get("status") != "closed":
            continue
        report.scanned += 1
        ticket_id = int(summary["id"])
        if await svc.store.has_ticket_chunks(SOURCE, ticket_id):
            report.skipped_existing += 1
            continue
        try:
            ticket = svc.gorgias.parse_ticket(await svc.gorgias.get_ticket_raw(ticket_id))
        except Exception as exc:
            report.errors.append(f"{ticket_id}: {exc}")
            continue
        turns = ticket_to_turns(ticket, helpdesk)
        if not is_usable(turns):
            report.skipped_unusable += 1
            continue
        category = ticket.existing_tags[0] if ticket.existing_tags else None
        for i, chunk in enumerate(chunk_turns(ticket.subject, turns)):
            pending.append(
                {
                    "source": SOURCE,
                    "title": ticket.subject,
                    "category": category,
                    "content": chunk,
                    "metadata": {"ticket_id": ticket_id, "chunk": i, "tags": ticket.existing_tags},
                }
            )
        report.ingested += 1
        if len(pending) >= EMBED_BATCH:
            report.chunks += await _flush(svc, pending)

    report.chunks += await _flush(svc, pending)
    log.info("tickets.synced", **{k: v for k, v in report.__dict__.items() if k != "errors"})
    return report


async def _flush(svc: Services, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    vectors = await svc.llm.embed([r["content"] for r in rows])
    for row, vector in zip(rows, vectors, strict=True):
        row["embedding"] = vector
    count = await svc.store.insert_chunks("past_ticket", rows, replace_source=None)
    rows.clear()
    return count
