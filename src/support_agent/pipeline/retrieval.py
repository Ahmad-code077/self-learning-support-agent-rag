"""Fetch everything the writer needs, in parallel: knowledge, lessons and live order data."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any

from support_agent.integrations.http import IntegrationError
from support_agent.logging import get_logger
from support_agent.models import (
    DeviceDimensions,
    FitResult,
    KnowledgeHit,
    Lesson,
    Order,
    QueryPlan,
    TrackingStatus,
    WarehouseStatus,
)
from support_agent.prompts import load_prompt
from support_agent.services import Services

log = get_logger(__name__)

FIT_MARGIN_IN = 0.25


@dataclass
class RetrievedPackage:
    procedures: list[KnowledgeHit] = field(default_factory=list)
    knowledge: list[KnowledgeHit] = field(default_factory=list)
    past_tickets: list[KnowledgeHit] = field(default_factory=list)
    lessons: list[Lesson] = field(default_factory=list)
    warehouse: WarehouseStatus | None = None
    tracking: TrackingStatus | None = None
    fit: FitResult | None = None
    tool_errors: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "procedures": len(self.procedures),
            "knowledge": len(self.knowledge),
            "past_tickets": len(self.past_tickets),
            "lessons": len(self.lessons),
            "warehouse": self.warehouse.phase if self.warehouse else None,
            "tracking": self.tracking.status if self.tracking else None,
            "fit": self.fit.confirmed if self.fit else None,
            "tool_errors": self.tool_errors,
        }


def _dedupe(hits: list[KnowledgeHit], k: int) -> list[KnowledgeHit]:
    best: dict[int, KnowledgeHit] = {}
    for h in hits:
        if h.id not in best or h.similarity > best[h.id].similarity:
            best[h.id] = h
    return sorted(best.values(), key=lambda h: h.similarity, reverse=True)[:k]


async def retrieve(svc: Services, plan: QueryPlan, orders: list[Order]) -> RetrievedPackage:
    cfg = svc.settings.app.retrieval
    queries = [q for q in (plan.search_query, plan.sub_query) if q.strip()]
    embeddings = await svc.llm.embed(queries) if queries else []
    pkg = RetrievedPackage()

    async def collect(collection: str, k: int) -> list[KnowledgeHit]:
        results = await asyncio.gather(
            *(svc.store.search(collection, e, k, cfg.min_similarity) for e in embeddings)  # type: ignore[arg-type]
        )
        return _dedupe([h for r in results for h in r], k * max(len(embeddings), 1))

    async def collect_lessons() -> list[Lesson]:
        if not embeddings:
            return []
        return await svc.store.search_lessons(embeddings[0], cfg.lesson_k, cfg.min_similarity)

    tasks: dict[str, Awaitable[Any]] = {
        "procedures": collect("sop", cfg.sop_k),
        "knowledge": collect("kb", cfg.kb_k),
        "past_tickets": collect("past_ticket", cfg.past_ticket_k),
        "lessons": collect_lessons(),
    }
    tracking_number = plan.tracking_number or _tracking_from_orders(plan.order_number, orders)
    if plan.lookup_warehouse and plan.order_number and svc.floship:
        tasks["warehouse"] = svc.floship.order_status(plan.order_number)
    if plan.lookup_carrier and tracking_number and svc.fedex:
        tasks["tracking"] = svc.fedex.track(tracking_number)
    if plan.fit.needed:
        tasks["fit"] = check_fit(svc, plan)

    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for name, result in zip(tasks, results, strict=True):
        if isinstance(result, BaseException):
            reason = str(result) if isinstance(result, IntegrationError) else repr(result)
            log.warning("retrieval.tool_failed", tool=name, error=reason)
            pkg.tool_errors.append(f"{name}: {reason}")
            continue
        setattr(pkg, name, result)

    if plan.lookup_warehouse and pkg.warehouse is None:
        pkg.warehouse = WarehouseStatus(
            found=False,
            needs_human=True,
            reason="Warehouse status could not be checked; it needs a manual look.",
        )
    return pkg


def _tracking_from_orders(order_number: str, orders: list[Order]) -> str:
    for order in orders:
        if order.order_number == order_number and order.tracking_numbers:
            return order.tracking_numbers[0]
    return ""


async def check_fit(svc: Services, plan: QueryPlan) -> FitResult:
    req = plan.fit
    spec = await svc.store.product_spec(req.product_sku) if req.product_sku else None
    if spec is None:
        return FitResult(
            checked=True,
            facts="FIT CHECK: the product's inside measurements are not on file. Do not say "
            "whether it fits; say the team will confirm.",
        )

    if req.customer_length_in and req.customer_width_in:
        dims = DeviceDimensions(
            found=True,
            length_in=req.customer_length_in,
            width_in=req.customer_width_in,
            thickness_in=req.customer_thickness_in,
            confidence="high",
            reason="measurements given by the customer",
        )
    elif svc.serpapi and req.device_model:
        text = await svc.serpapi.device_specs(req.device_model)
        app = svc.settings.app
        dims = await svc.llm.parse(
            model=app.models.fit_extractor,
            instructions=load_prompt("fit_extractor", app.brand),
            user=f"Device: {req.device_model}\n\nSEARCH RESULTS:\n{text}",
            schema=DeviceDimensions,
        )
    else:
        dims = DeviceDimensions(
            found=False,
            length_in=0,
            width_in=0,
            thickness_in=0,
            confidence="low",
            reason="no device model or measurements given",
        )
    return compare_fit(req.device_model, spec, dims)


def compare_fit(device: str, spec: dict[str, Any], dims: DeviceDimensions) -> FitResult:
    if not dims.found or dims.confidence != "high":
        return FitResult(
            checked=True,
            facts=(
                f"FIT CHECK: dimensions for '{device or 'the device'}' are not confirmed "
                f"({dims.reason}). Do not say whether it fits. Ask for the exact model and "
                "screen size, or the device measurements in inches."
            ),
        )
    long_side = max(dims.length_in, dims.width_in)
    short_side = min(dims.length_in, dims.width_in)
    tests = [
        ("length", long_side, float(spec["inner_length_in"])),
        ("width", short_side, float(spec["inner_width_in"])),
        ("thickness", dims.thickness_in, float(spec["inner_depth_in"])),
    ]
    snug = []
    for label, size, limit in tests:
        if not size:
            continue
        if size > limit:
            return FitResult(
                checked=True,
                confirmed=True,
                facts=f'FIT CHECK: does NOT fit {spec["name"]}. The {label} is {size}" and the '
                f'limit is {limit}".',
            )
        if size > limit - FIT_MARGIN_IN:
            snug.append(f'{label} {size}" vs {limit}"')
    verdict = "fits, but snugly (" + ", ".join(snug) + ")" if snug else "fits comfortably"
    return FitResult(
        checked=True,
        confirmed=True,
        facts=f"FIT CHECK: '{device}' ({dims.length_in}x{dims.width_in}x{dims.thickness_in} in) "
        f"{verdict} in {spec['name']}.",
    )
