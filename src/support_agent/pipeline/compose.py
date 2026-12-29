"""Write the reply, then review it."""

from __future__ import annotations

import json

from support_agent.models import DraftReply, Evaluation, Order, QueryPlan, TicketContext
from support_agent.pipeline import render
from support_agent.pipeline.retrieval import RetrievedPackage
from support_agent.prompts import load_prompt
from support_agent.services import Services


def _order_status_block(pkg: RetrievedPackage, tracking_url_template: str) -> str:
    if pkg.warehouse is None and pkg.tracking is None:
        return "ORDER STATUS: not checked for this ticket."
    status: dict[str, object] = {}
    if pkg.warehouse:
        status["warehouse"] = pkg.warehouse.model_dump(mode="json", exclude_none=True)
    if pkg.tracking:
        status["courier"] = pkg.tracking.model_dump(mode="json", exclude_none=True)
    url = pkg.warehouse.tracking_url if pkg.warehouse else None
    if not url and pkg.tracking and pkg.tracking.found and pkg.tracking.tracking_number:
        url = tracking_url_template.format(tracking_number=pkg.tracking.tracking_number)
    return (
        "ORDER STATUS:\n"
        + json.dumps(status, indent=1, default=str)
        + f"\nTRACKING LINK (use exactly as given, never build your own): {url or 'none'}"
    )


def writer_input(
    svc: Services,
    ticket: TicketContext,
    orders: list[Order],
    plan: QueryPlan,
    pkg: RetrievedPackage,
    allowed_tags: list[str],
) -> str:
    app = svc.settings.app
    procedures = (
        render.hits("PROCEDURES (apply only those whose conditions match)", pkg.procedures)
        if pkg.procedures
        else "PROCEDURES: none retrieved. No procedure covers this request, so set "
        "requires_human=true."
    )
    parts = [
        "===== LIVE TICKET =====",
        render.ticket_header(ticket, app.brand.timezone),
        "CONVERSATION:\n" + render.conversation(ticket),
        "INTERNAL NOTES (earlier actions and promises, do not contradict):\n"
        + render.internal_notes(ticket),
        "ORDERS ON FILE:\n" + render.orders(orders),
        f"ALLOWED TAGS: {', '.join(allowed_tags) or '(none)'}",
        f"TAGS ALREADY ON TICKET (do not repeat): {', '.join(ticket.existing_tags) or '(none)'}",
        "===== RETRIEVED PACKAGE =====",
        f"Classification: {plan.classification.model_dump_json()}",
        f"Planner human check: {plan.requires_human} {plan.human_reason}".strip(),
        procedures,
        render.hits("KNOWLEDGE", pkg.knowledge),
        render.hits("PAST REPLIES (tone only)", pkg.past_tickets),
        render.lessons(pkg.lessons),
        _order_status_block(pkg, app.brand.tracking_url_template),
    ]
    if pkg.fit:
        parts.append(pkg.fit.facts)
    if pkg.tool_errors:
        parts.append(
            "LOOKUPS THAT FAILED (do not guess what they would have said): "
            + "; ".join(pkg.tool_errors)
        )
    return "\n\n".join(parts)


async def write_reply(svc: Services, context: str, feedback: str | None = None) -> DraftReply:
    app = svc.settings.app
    user = context
    if feedback:
        user += f"\n\n===== REVIEWER FEEDBACK ON YOUR PREVIOUS DRAFT =====\n{feedback}"
    return await svc.llm.parse(
        model=app.models.writer,
        instructions=load_prompt("writer", app.brand),
        user=user,
        schema=DraftReply,
    )


async def evaluate_reply(svc: Services, context: str, draft: DraftReply) -> Evaluation:
    app = svc.settings.app
    user = (
        context
        + "\n\n===== PROPOSED REPLY =====\n"
        + draft.message_to_send
        + f"\n\nWriter requires_human: {draft.requires_human} {draft.human_reason}"
        + f"\nInternal note: {draft.internal_note}"
    )
    return await svc.llm.parse(
        model=app.models.evaluator,
        instructions=load_prompt("evaluator", app.brand),
        user=user,
        schema=Evaluation,
    )
