"""Intent classification and query planning."""

from __future__ import annotations

import json

from support_agent.llm import Tool
from support_agent.models import IntentResult, Order, QueryPlan, TicketContext
from support_agent.pipeline import render
from support_agent.prompts import load_prompt
from support_agent.services import Services

_SEARCH_PARAMS = {
    "type": "object",
    "properties": {"query": {"type": "string", "description": "Short topic phrase."}},
    "required": ["query"],
    "additionalProperties": False,
}

PLANNER_TOOLS = [
    Tool(
        name="search_procedures",
        description="Search the support procedures (what to do in a situation).",
        parameters=_SEARCH_PARAMS,
    ),
    Tool(
        name="search_knowledge",
        description="Search product, shipping, returns and store facts.",
        parameters=_SEARCH_PARAMS,
    ),
]


async def classify_intent(svc: Services, ticket: TicketContext) -> IntentResult:
    app = svc.settings.app
    user = (
        render.ticket_header(ticket, app.brand.timezone)
        + "\nCONVERSATION (for context only):\n"
        + render.conversation(ticket)
    )
    return await svc.llm.parse(
        model=app.models.intent,
        instructions=load_prompt("intent", app.brand),
        user=user,
        schema=IntentResult,
    )


async def plan_query(
    svc: Services, ticket: TicketContext, orders: list[Order], intent: IntentResult
) -> tuple[QueryPlan, list[dict[str, object]]]:
    app = svc.settings.app

    async def search(collection: str, args: dict[str, object]) -> str:
        query = str(args.get("query", ""))
        [embedding] = await svc.llm.embed([query])
        found = await svc.store.search(
            collection,  # type: ignore[arg-type]
            embedding,
            k=3,
            min_similarity=app.retrieval.min_similarity,
        )
        return (
            json.dumps(
                [
                    {"title": h.title, "category": h.category, "content": h.content[:800]}
                    for h in found
                ]
            )
            or "[]"
        )

    user = "\n".join(
        [
            render.ticket_header(ticket, app.brand.timezone),
            f"Intent check: {intent.model_dump_json()}",
            "\nCONVERSATION:\n" + render.conversation(ticket),
            "\nINTERNAL NOTES:\n" + render.internal_notes(ticket),
            "\nORDERS ON FILE:\n" + render.orders(orders),
        ]
    )
    return await svc.llm.parse_with_tools(
        model=app.models.planner,
        instructions=load_prompt("planner", app.brand),
        user=user,
        schema=QueryPlan,
        tools=PLANNER_TOOLS,
        handlers={
            "search_procedures": lambda a: search("sop", a),
            "search_knowledge": lambda a: search("kb", a),
        },
        max_rounds=app.thresholds.planner_max_tool_rounds,
    )
