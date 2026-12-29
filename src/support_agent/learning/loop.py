"""Learn from people: compare escalated AI drafts with the replies the team actually sent."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from support_agent.guardrails import untrusted
from support_agent.logging import get_logger
from support_agent.models import LessonCheck, Message
from support_agent.privacy import mask_pii
from support_agent.prompts import load_prompt
from support_agent.services import Services

log = get_logger(__name__)


@dataclass
class LearningReport:
    checked: int = 0
    learned: int = 0
    rejected: int = 0
    waiting: int = 0
    no_human_reply: int = 0
    lessons: list[str] = field(default_factory=list)


def first_human_reply(conversation: list[Message], after: datetime, agent_name: str) -> str | None:
    for m in conversation:
        if m.role == "agent" and m.author != agent_name and m.created_at > after and m.text.strip():
            return m.text
    return None


async def run_learning(svc: Services) -> LearningReport:
    app = svc.settings.app
    now = datetime.now(UTC)
    drafts = await svc.store.pending_drafts(
        older_than=now - timedelta(hours=app.learning.min_draft_age_hours),
        newer_than=now - timedelta(days=30),
    )
    report = LearningReport()
    for draft in drafts:
        report.checked += 1
        await _learn_one(svc, draft, now, report)
    log.info("learning.done", **{k: v for k, v in report.__dict__.items() if k != "lessons"})
    return report


async def _learn_one(
    svc: Services, draft: dict[str, Any], now: datetime, report: LearningReport
) -> None:
    app = svc.settings.app
    ticket = svc.gorgias.parse_ticket(await svc.gorgias.get_ticket_raw(draft["ticket_id"]))
    human = first_human_reply(ticket.conversation, draft["created_at"], app.helpdesk.agent_name)
    if human is None:
        if now - draft["created_at"] > timedelta(hours=app.learning.lookback_hours):
            await svc.store.mark_draft(draft["id"], "no_human_reply")
            report.no_human_reply += 1
        else:
            report.waiting += 1
        return

    check = await svc.llm.parse(
        model=app.models.lesson_checker,
        instructions=load_prompt("lesson_checker", app.brand),
        user=(
            "CUSTOMER MESSAGE:\n"
            + untrusted("customer", mask_pii(draft["customer_message"]))
            + "\n\nAI DRAFT:\n"
            + untrusted("ai_draft", mask_pii(draft["draft_reply"]))
            + "\n\nREPLY THE AGENT SENT:\n"
            + untrusted("agent_reply", mask_pii(human))
        ),
        schema=LessonCheck,
    )
    if not check.passed:
        await svc.store.mark_draft(draft["id"], "rejected")
        report.rejected += 1
        log.info("learning.rejected", draft_id=draft["id"], topic=check.topic)
        return

    [embedding] = await svc.llm.embed([f"{check.situation}\n{check.lesson}"])
    await svc.store.insert_lesson(
        draft_id=draft["id"],
        topic=check.topic,
        situation=check.situation,
        lesson=check.lesson,
        example_reply=mask_pii(check.example_reply),
        embedding=embedding,
    )
    await svc.store.mark_draft(draft["id"], "learned")
    report.learned += 1
    report.lessons.append(f"{check.topic}: {check.lesson}")
    log.info("learning.learned", draft_id=draft["id"], topic=check.topic)
