from datetime import UTC, datetime

from support_agent.config import Helpdesk
from support_agent.evals import EvalCase, build_report
from support_agent.knowledge.tickets import chunk_turns, is_usable, ticket_to_turns
from support_agent.models import Message, TicketContext
from support_agent.pipeline.orchestrator import Outcome, RunResult
from support_agent.pipeline.runlog import RunLog


def _ticket(*msgs: tuple[str, str]) -> TicketContext:
    return TicketContext(
        ticket_id=9,
        subject="Return question",
        status="closed",
        channel="email",
        customer_name="Sam",
        customer_email="s@example.com",
        conversation=[
            Message(
                role=role,
                author="x",
                text=text,  # type: ignore[arg-type]
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
            for role, text in msgs
        ],
        internal_notes=[],
        existing_tags=["returns"],
    )


def test_turns_drop_auto_replies_and_mask_pii() -> None:
    ticket = _ticket(
        ("customer", "Can I return it? my email is sam@example.com"),
        ("agent", "Thanks for your patience! We aim to reply in 2 days."),
        ("agent", "Yes, within 30 days. Use the portal."),
    )
    turns = ticket_to_turns(ticket, Helpdesk())
    assert len(turns) == 2
    assert "sam@example.com" not in turns[0]
    assert is_usable(turns)


def test_ticket_without_agent_answer_is_unusable() -> None:
    assert not is_usable(ticket_to_turns(_ticket(("customer", "hello?")), Helpdesk()))


def test_chunks_keep_whole_turns_and_subject() -> None:
    turns = [f"Customer: {'q' * 500}", f"Agent: {'a' * 500}", f"Customer: {'b' * 500}"]
    chunks = chunk_turns("Return question", turns, max_chars=1200)
    assert len(chunks) == 2
    assert all(c.startswith("Subject: Return question") for c in chunks)


def _result(ticket_id: int, outcome: Outcome, writes: int) -> RunResult:
    log = RunLog(ticket_id=ticket_id, dry_run=True)
    log.steps = [{"step": "write", "duration_ms": 1000, "status": "ok"} for _ in range(writes)]
    return RunResult(log=log, outcome=outcome)


def test_eval_report_scores_outcomes() -> None:
    cases = [EvalCase(1, "sent"), EvalCase(2, "escalated"), EvalCase(3)]
    results = [
        _result(1, Outcome.SENT, 1),
        _result(2, Outcome.SENT, 2),
        _result(3, Outcome.FAILED, 1),
    ]
    report = build_report(cases, results)
    assert report.outcome_accuracy == 0.5
    assert report.rewrite_rate == round(1 / 3, 3)
    assert report.failure_rate == round(1 / 3, 3)
    assert report.mismatches[0]["ticket_id"] == 2
