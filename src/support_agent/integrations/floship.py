"""Floship warehouse: where an order is before and at hand-off to the courier."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import httpx

from support_agent.config import Secrets, require
from support_agent.integrations.http import new_client, request_json
from support_agent.models import WarehouseStatus

SERVICE = "floship"
BASE_URL = "https://admin.floship.com/api/v2"

PROBLEM_TRACKING_STATUSES = {
    "AttemptFail",
    "Exception",
    "OnHold",
    "Expired",
    "NotFound",
    "Lost",
    "ClaimSent",
    "Returned",
    "Canceled",
}
PENDING_APPROVAL_MAX_DAYS = 2
_PREORDER = re.compile(r"pre-?order", re.IGNORECASE)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def parse_search(payload: dict[str, Any], now: datetime | None = None) -> WarehouseStatus:
    results = payload.get("results") or []
    if not results:
        return WarehouseStatus(
            found=False,
            needs_human=True,
            reason="Order not found in the warehouse system; it may not have synced yet.",
        )
    if len(results) > 1:
        return WarehouseStatus(
            found=False,
            needs_human=True,
            reason=f"Warehouse search returned {len(results)} orders; the match is ambiguous.",
        )

    r = results[0]
    tags = [str(t) for t in r.get("tags") or []]
    is_preorder = any(_PREORDER.search(t) for t in tags)
    status = str(r.get("status") or "").lower()
    created = _parse_dt(r.get("create_date"))
    needs_human, reason = False, None

    if status == "canceled":
        phase = "cancelled"
        needs_human, reason = True, "Order is cancelled in the warehouse system."
    elif status == "fulfilled":
        phase = "handed_to_courier"
        if r.get("tracking_status") in PROBLEM_TRACKING_STATUSES:
            needs_human, reason = True, f"Courier reports {r['tracking_status']}."
    else:
        phase = "at_our_warehouse"
        if status == "incomplete":
            needs_human = True
            reason = f"Warehouse status is incomplete (exception {r.get('exception_code')})."
        elif status == "pending_approval" and not is_preorder and created:
            days = ((now or datetime.now(UTC)) - created).days
            if days > PENDING_APPROVAL_MAX_DAYS:
                needs_human = True
                reason = f"Pending approval for {days} days, past the normal processing window."

    packages = (r.get("shipping_extra_fields") or {}).get("packages") or []
    tracking_number = r.get("tracking_number") or None
    return WarehouseStatus(
        found=True,
        phase=phase,
        status=r.get("status"),
        tracking_status=r.get("tracking_status"),
        tracking_number=tracking_number,
        tracking_url=r.get("tracking_url") if tracking_number else None,
        courier=(r.get("courier") or {}).get("name"),
        package_count=max(len(packages), 1),
        is_editable=r.get("is_editable") is True,
        is_preorder=is_preorder,
        created_at=created,
        needs_human=needs_human,
        reason=reason,
    )


class FloshipClient:
    def __init__(self, secrets: Secrets, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or new_client(
            headers={
                "Authorization": f"Token {require(secrets.floship_api_key, 'FLOSHIP_API_KEY')}"
            }
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def order_status(self, order_number: str) -> WarehouseStatus:
        data = await request_json(
            self._client, SERVICE, "GET", f"{BASE_URL}/orders/", params={"search": order_number}
        )
        return parse_search(data)
