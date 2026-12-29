"""Shopify Admin GraphQL: a customer's recent orders."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from support_agent.config import Secrets, require
from support_agent.integrations.http import IntegrationError, new_client, request_json
from support_agent.models import Order, OrderLine

SERVICE = "shopify"
API_VERSION = "2025-10"

ORDERS_QUERY = """
query CustomerOrders($query: String!, $first: Int!) {
  orders(first: $first, query: $query, sortKey: CREATED_AT, reverse: true) {
    nodes {
      name
      createdAt
      cancelledAt
      displayFinancialStatus
      displayFulfillmentStatus
      totalPriceSet { shopMoney { amount currencyCode } }
      shippingAddress { city country address2 }
      fulfillments(first: 5) { trackingInfo { number } }
      lineItems(first: 20) { nodes { name sku quantity } }
    }
  }
}
"""


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def parse_order(node: dict[str, Any]) -> Order:
    address = node.get("shippingAddress") or {}
    money = ((node.get("totalPriceSet") or {}).get("shopMoney")) or {}
    tracking = [
        info["number"]
        for f in node.get("fulfillments") or []
        for info in f.get("trackingInfo") or []
        if info.get("number")
    ]
    return Order(
        order_number=str(node.get("name") or "").lstrip("#"),
        created_at=_parse_dt(node.get("createdAt")),
        cancelled_at=_parse_dt(node.get("cancelledAt")),
        financial_status=node.get("displayFinancialStatus"),
        fulfillment_status=node.get("displayFulfillmentStatus"),
        total_price=f"{money.get('amount')} {money.get('currencyCode')}" if money else None,
        shipping_city=address.get("city"),
        shipping_country=address.get("country"),
        has_secondary_address_line=bool((address.get("address2") or "").strip()),
        tracking_numbers=tracking,
        lines=[
            OrderLine(name=li["name"], sku=li.get("sku"), quantity=li.get("quantity") or 1)
            for li in (node.get("lineItems") or {}).get("nodes") or []
        ],
    )


class ShopifyClient:
    def __init__(self, secrets: Secrets, client: httpx.AsyncClient | None = None) -> None:
        store = require(secrets.shopify_store, "SHOPIFY_STORE")
        self.url = f"https://{store}.myshopify.com/admin/api/{API_VERSION}/graphql.json"
        self._client = client or new_client(
            headers={
                "X-Shopify-Access-Token": require(
                    secrets.shopify_access_token, "SHOPIFY_ACCESS_TOKEN"
                )
            }
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def orders_for_customer(self, email: str, limit: int = 10) -> list[Order]:
        data = await request_json(
            self._client,
            SERVICE,
            "POST",
            self.url,
            json={"query": ORDERS_QUERY, "variables": {"query": f"email:{email}", "first": limit}},
        )
        if data.get("errors"):
            raise IntegrationError(SERVICE, str(data["errors"])[:300])
        nodes = ((data.get("data") or {}).get("orders") or {}).get("nodes") or []
        return [parse_order(n) for n in nodes]
