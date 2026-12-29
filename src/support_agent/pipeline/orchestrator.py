"""Run one ticket end to end: read → understand → retrieve → write → review → act → record."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import structlog

from support_agent import guardrails, tracing
from support_agent.integrations.http import IntegrationError
from support_agent.logging import get_logger
from support_agent.models import (
    Category,
    DraftReply,
    Evaluation,
    IntentResult,
    Order,
    QueryPlan,
    TicketContext,
    Verdict,
)
from support_agent.pipeline import compose, understand
from support_agent.pipeline.eligibility import check_eligibility, should_send_handoff
from support_agent.pipeline.retrieval import RetrievedPackage, retrieve
from support_agent.pipeline.runlog import RunLog
from support_agent.services import Services

log = get_logger(__name__)


class Outcome(StrEnum):
    SKIPPED = "skipped"
    NO_REPLY_NEEDED = "no_reply_needed"
    SENT = "sent"
    ESCALATED = "escalated"
    ABORTED_NEW_MESSAGE = "aborted_new_message"
    FAILED = "failed"


@dataclass
class RunResult:
    log: RunLog
    outcome: Outcome = Outcome.FAILED
    reason: str = ""
    ticket: TicketContext | None = None
    intent: IntentResult | None = None
    plan: QueryPlan | None = None
    package: RetrievedPackage | None = None
    draft: DraftReply | None = None
    evaluation: Evaluation | None = None
    actions: list[str] = field(default_factory=list)
    error: str | None = None

    def record(self) -> dict[str, Any]:
        return {
            "id": self.log.run_id,
            "ticket_id": self.log.ticket_id,
            "dry_run": self.log.dry_run,
            "outcome": self.outcome.value,
            "intent": self.intent,
            "plan": self.plan,
            "draft": self.draft,
            "evaluation": self.evaluation,
            "steps": self.log.steps,
            "error": self.error,
        }


async def process_ticket(
    svc: Services, ticket_id: int, *, dry_run: bool, persist: bool = True
) -> RunResult:
    run = RunLog(ticket_id=ticket_id, dry_run=dry_run)
    result = RunResult(log=run)
    structlog.contextvars.bind_contextvars(
        run_id=str(run.run_id), ticket_id=ticket_id, dry_run=dry_run
    )
    try:
        with tracing.trace(
            "support-ticket",
            session_id=str(ticket_id),
            metadata={"run_id": str(run.run_id), "dry_run": dry_run},
        ):
            await _run(svc, result)
    except Exception as exc:
        result.outcome = Outcome.FAILED
        result.error = f"{type(exc).__name__}: {exc}"
        log.exception("run.failed")
    finally:
        log.info("run.finished", outcome=result.outcome.value, reason=result.reason)
        if persist:
            try:
                await svc.store.save_run(result.record())
            except Exception:
                log.exception("run.persist_failed")
        structlog.contextvars.clear_contextvars()
        tracing.flush()
    return result


async def _run(svc: Services, r: RunResult) -> None:
    app = svc.settings.app
    run = r.log

    with run.step("read_ticket") as s:
        raw = await svc.gorgias.get_ticket_raw(run.ticket_id)
        ticket = r.ticket = svc.gorgias.parse_ticket(raw)
        s.update(
            messages=len(ticket.conversation),
            notes=len(ticket.internal_notes),
            channel=ticket.channel,
        )

    with run.step("eligibility") as s:
        decision = check_eligibility(ticket, app.helpdesk)
        s.update(eligible=decision.eligible, reason=decision.reason)
    if not decision.eligible:
        r.outcome, r.reason = Outcome.SKIPPED, decision.reason
        return

    with run.step("input_screen") as s:
        latest_text = ticket.latest_customer_message.text if ticket.latest_customer_message else ""
        screen = guardrails.screen_input(latest_text)
        s.update(flagged=screen.flagged, matches=screen.matches, truncated=screen.truncated)
    if screen.flagged and app.safety.escalate_on_injection:
        await _escalate(svc, r, ticket, "possible prompt injection: " + ", ".join(screen.matches))
        return

    orders = await _load_orders(svc, r, ticket)

    with run.step("intent") as s:
        intent = r.intent = await understand.classify_intent(svc, ticket)
        s.update(
            category=intent.category.value,
            intent=intent.intent,
            confidence=intent.confidence,
            subject=intent.subject,
        )

    if intent.category in (Category.COURTESY_REPLY, Category.OTHER):
        r.outcome, r.reason = Outcome.NO_REPLY_NEEDED, f"{intent.category.value}/{intent.intent}"
        return

    low_confidence = intent.confidence < app.thresholds.intent_min_confidence
    if intent.category == Category.HUMAN_ESCALATION or low_confidence:
        reason = "low intent confidence" if low_confidence else f"escalation: {intent.intent}"
        await _escalate(
            svc, r, ticket, reason, handoff=should_send_handoff(intent, ticket, app.helpdesk)
        )
        return

    with run.step("plan") as s:
        plan, calls = await understand.plan_query(svc, ticket, orders, intent)
        r.plan = plan
        s.update(
            search_query=plan.search_query,
            sub_query=plan.sub_query,
            family=plan.classification.procedure_family,
            order=plan.order_number,
            warehouse=plan.lookup_warehouse,
            carrier=plan.lookup_carrier,
            fit=plan.fit.needed,
            requires_human=plan.requires_human,
            tool_calls=calls,
        )

    with run.step("retrieve") as s:
        pkg = r.package = await retrieve(svc, plan, orders)
        s.update(**pkg.summary())

    allowed_tags = await _allowed_tags(svc)
    context = compose.writer_input(svc, ticket, orders, plan, pkg, allowed_tags)

    feedback: str | None = None
    for attempt in range(app.thresholds.max_rewrites + 1):
        with run.step("write") as s:
            draft = r.draft = await compose.write_reply(svc, context, feedback)
            s.update(
                attempt=attempt + 1,
                requires_human=draft.requires_human,
                tags=draft.suggested_tags,
                chars=len(draft.message_to_send),
            )
        with run.step("evaluate") as s:
            evaluation = r.evaluation = await compose.evaluate_reply(svc, context, draft)
            s.update(
                verdict=evaluation.verdict.value,
                reason=evaluation.reason,
                issues=[i.category for i in evaluation.issues],
            )
        if evaluation.verdict != Verdict.REWRITE:
            break
        feedback = f"{evaluation.reason}\nFix: {evaluation.next_step}"

    if evaluation.verdict == Verdict.SKIP:
        r.outcome, r.reason = Outcome.SKIPPED, f"evaluator: {evaluation.reason}"
        return

    with run.step("freshness_check") as s:
        latest = ticket.latest_customer_message
        fresh = await svc.gorgias.latest_customer_message_time(ticket.ticket_id)
        changed = bool(latest and fresh and fresh > latest.created_at)
        s.update(new_customer_message=changed)
    if changed:
        r.outcome, r.reason = Outcome.ABORTED_NEW_MESSAGE, "customer wrote again during the run"
        return

    with run.step("output_check") as s:
        tracking_url = pkg.warehouse.tracking_url if pkg.warehouse else None
        if not tracking_url and pkg.tracking and pkg.tracking.tracking_number:
            tracking_url = app.brand.tracking_url_template.format(
                tracking_number=pkg.tracking.tracking_number
            )
        check = guardrails.check_reply(
            draft.message_to_send,
            allowed_domains=app.safety.allowed_link_domains,
            customer_email=ticket.customer_email,
            internal_notes=[n.text for n in ticket.internal_notes],
            tracking_url=tracking_url,
        )
        s.update(ok=check.ok, problems=check.problems)

    blockers = _human_blockers(plan, pkg, draft, evaluation)
    blockers += [f"output check: {p}" for p in check.problems]
    if blockers:
        await _escalate(svc, r, ticket, "; ".join(blockers), draft=draft)
    else:
        await _send(svc, r, ticket, draft)


def _human_blockers(
    plan: QueryPlan, pkg: RetrievedPackage, draft: DraftReply, evaluation: Evaluation
) -> list[str]:
    reasons = []
    if evaluation.verdict != Verdict.PASS:
        reasons.append(f"evaluator {evaluation.verdict.value}: {evaluation.reason}")
    if draft.requires_human:
        reasons.append(f"writer: {draft.human_reason}")
    if plan.requires_human:
        reasons.append(f"planner: {plan.human_reason}")
    if pkg.warehouse and pkg.warehouse.needs_human:
        reasons.append(f"warehouse: {pkg.warehouse.reason}")
    if pkg.tracking and pkg.tracking.returning_to_shipper:
        reasons.append("courier: package is returning to sender")
    return reasons


async def _load_orders(svc: Services, r: RunResult, ticket: TicketContext) -> list[Order]:
    with r.log.step("orders") as s:
        if not (svc.shopify and ticket.customer_email):
            s.update(skipped="shopify not configured or no customer email")
            return []
        try:
            orders = await svc.shopify.orders_for_customer(ticket.customer_email)
        except IntegrationError as exc:
            s.update(error=str(exc))
            return []
        s.update(count=len(orders), numbers=[o.order_number for o in orders[:5]])
        return orders


async def _allowed_tags(svc: Services) -> list[str]:
    try:
        return await svc.gorgias.list_tags()
    except IntegrationError as exc:
        log.warning("tags.unavailable", error=str(exc))
        return []


async def _send(svc: Services, r: RunResult, ticket: TicketContext, draft: DraftReply) -> None:
    app = svc.settings.app
    tags = [t for t in draft.suggested_tags if t not in ticket.existing_tags] + [app.handled_tag]
    with r.log.step("act") as s:
        if r.log.dry_run:
            r.actions = ["(dry run) would send reply", f"(dry run) would add tags {tags}"]
        else:
            await svc.gorgias.post_internal_note(ticket.ticket_id, draft.internal_note)
            await svc.gorgias.post_reply(ticket, draft.message_to_send)
            await svc.gorgias.add_tags(ticket.ticket_id, tags)
            r.actions = ["posted internal note", "sent reply", f"added tags {tags}"]
        s.update(actions=r.actions)
    r.outcome, r.reason = Outcome.SENT, "evaluator passed and no human check required"


async def _escalate(
    svc: Services,
    r: RunResult,
    ticket: TicketContext,
    reason: str,
    *,
    draft: DraftReply | None = None,
    handoff: bool = False,
) -> None:
    app = svc.settings.app
    ticket_url = svc.gorgias.ticket_url.format(ticket_id=ticket.ticket_id)
    summary = (
        r.plan.classification.issue_summary if r.plan else (r.intent.subject if r.intent else "")
    )
    with r.log.step("act") as s:
        actions: list[str] = []
        if r.log.dry_run:
            actions.append(f"(dry run) would escalate: {reason}")
            if handoff:
                actions.append("(dry run) would send the hand-off acknowledgement")
            if draft:
                actions.append("(dry run) would post the draft as an internal note")
        else:
            if handoff:
                first = ticket.customer_name.split()[0] if ticket.customer_name else "there"
                await svc.gorgias.post_reply(
                    ticket,
                    app.helpdesk.handoff_message.format(
                        first_name=first, signature=app.brand.signature
                    ),
                )
                actions.append("sent hand-off acknowledgement")
            note = f"AI escalation: {reason}"
            if draft:
                note += f"\n\nSuggested reply:\n{draft.message_to_send}\n\n{draft.internal_note}"
            await svc.gorgias.post_internal_note(ticket.ticket_id, note)
            await svc.gorgias.add_tags(ticket.ticket_id, [app.escalation_tag])
            actions += ["posted internal note", f"added tag {app.escalation_tag}"]
            if svc.clickup:
                await svc.clickup.alert_human(ticket_url, reason, summary)
                actions.append("alerted team in ClickUp")
            if draft and ticket.latest_customer_message:
                await svc.store.save_draft(
                    run_id=r.log.run_id,
                    ticket_id=ticket.ticket_id,
                    intent=r.intent.intent if r.intent else None,
                    customer_message=ticket.latest_customer_message.text,
                    draft_reply=draft.message_to_send,
                    sent_by_ai=False,
                )
                actions.append("saved draft for the learning loop")
        r.actions = actions
        s.update(actions=actions, reason=reason)
    r.outcome, r.reason = Outcome.ESCALATED, reason
