"""Rules that decide whether the agent may act on a ticket at all. No LLM calls."""

from __future__ import annotations

from dataclasses import dataclass

from support_agent.config import Helpdesk
from support_agent.models import IntentResult, TicketContext

HANDOFF_INTENTS = {"angry_customer", "bad_service", "speak_to_someone", "legal_or_chargeback"}


@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    reason: str


def check_eligibility(ticket: TicketContext, helpdesk: Helpdesk) -> Eligibility:
    if ticket.channel in helpdesk.ignored_channels:
        return Eligibility(False, f"channel {ticket.channel} is not handled")
    latest = ticket.latest_customer_message
    if latest is None or (not latest.text.strip() and not latest.has_attachment):
        return Eligibility(False, "no customer message to answer")
    last = ticket.last_public_message
    if last is not None and last.role == "agent":
        return Eligibility(False, "the latest public message is from the team")
    if human_has_replied(ticket, helpdesk):
        return Eligibility(False, "a person has already replied publicly on this ticket")
    return Eligibility(True, "eligible")


def human_has_replied(ticket: TicketContext, helpdesk: Helpdesk) -> bool:
    return any(m.role == "agent" and m.author != helpdesk.agent_name for m in ticket.conversation)


def handoff_already_sent(ticket: TicketContext, helpdesk: Helpdesk) -> bool:
    marker = helpdesk.handoff_marker.lower()
    return any(m.role == "agent" and marker in m.text.lower() for m in ticket.conversation)


def should_send_handoff(intent: IntentResult, ticket: TicketContext, helpdesk: Helpdesk) -> bool:
    """Acknowledge an upset customer once, then leave the ticket to a person."""
    return (
        intent.category == "human_escalation"
        and intent.intent in HANDOFF_INTENTS
        and not human_has_replied(ticket, helpdesk)
        and not handoff_already_sent(ticket, helpdesk)
    )
