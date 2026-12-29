from datetime import UTC, datetime

from support_agent.config import Helpdesk
from support_agent.models import (
    Category,
    DeviceDimensions,
    IntentResult,
    Message,
    TicketContext,
)
from support_agent.pipeline.eligibility import check_eligibility, should_send_handoff
from support_agent.pipeline.retrieval import compare_fit

HELPDESK = Helpdesk(agent_name="Virtual Assistant")
SPEC = {
    "name": "15in Case",
    "inner_length_in": 14.0,
    "inner_width_in": 10.0,
    "inner_depth_in": 1.0,
}


def _msg(role: str, text: str, author: str = "Sam") -> Message:
    return Message(
        role=role,
        author=author,
        text=text,  # type: ignore[arg-type]
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _ticket(*messages: Message, channel: str = "email") -> TicketContext:
    return TicketContext(
        ticket_id=1,
        subject="s",
        status="open",
        channel=channel,
        customer_name="Sam Lee",
        customer_email="s@example.com",
        conversation=list(messages),
        internal_notes=[],
        existing_tags=[],
    )


def test_eligible_when_customer_spoke_last() -> None:
    assert check_eligibility(_ticket(_msg("customer", "hi")), HELPDESK).eligible


def test_not_eligible_when_team_spoke_last() -> None:
    t = _ticket(_msg("customer", "hi"), _msg("agent", "hello", "Virtual Assistant"))
    assert not check_eligibility(t, HELPDESK).eligible


def test_not_eligible_after_human_reply() -> None:
    t = _ticket(_msg("customer", "hi"), _msg("agent", "hello", "Alex"), _msg("customer", "ok?"))
    decision = check_eligibility(t, HELPDESK)
    assert not decision.eligible and "person" in decision.reason


def test_ignored_channel() -> None:
    t = _ticket(_msg("customer", "hi"), channel="instagram-direct-message")
    assert not check_eligibility(t, HELPDESK).eligible


def test_handoff_sent_once() -> None:
    intent = IntentResult(
        subject="angry",
        related=True,
        category=Category.HUMAN_ESCALATION,
        intent="angry_customer",
        confidence=0.9,
    )
    assert should_send_handoff(intent, _ticket(_msg("customer", "awful!")), HELPDESK)
    already = _ticket(
        _msg("customer", "awful!"),
        _msg("agent", "you can expect a reply within 2 business days", "Virtual Assistant"),
        _msg("customer", "still waiting"),
    )
    assert not should_send_handoff(intent, already, HELPDESK)


def _dims(length: float, width: float, thick: float, conf: str = "high") -> DeviceDimensions:
    return DeviceDimensions(
        found=True,
        length_in=length,
        width_in=width,
        thickness_in=thick,
        confidence=conf,
        reason="test",
    )  # type: ignore[arg-type]


def test_fit_comfortable_snug_and_no() -> None:
    assert "comfortably" in compare_fit("A", SPEC, _dims(12, 8, 0.5)).facts
    assert "snugly" in compare_fit("B", SPEC, _dims(13.9, 8, 0.5)).facts
    no = compare_fit("C", SPEC, _dims(14.5, 8, 0.5))
    assert "does NOT fit" in no.facts and no.confirmed


def test_fit_unconfirmed_dimensions_never_answer() -> None:
    result = compare_fit("D", SPEC, _dims(12, 8, 0.5, conf="medium"))
    assert not result.confirmed and "Do not say" in result.facts
