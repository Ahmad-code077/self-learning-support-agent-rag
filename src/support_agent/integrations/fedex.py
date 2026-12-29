"""FedEx Track API: live status, scans and exceptions for a tracking number."""

from __future__ import annotations

import re
import time
from typing import Any

import httpx

from support_agent.config import Secrets, require
from support_agent.integrations.http import new_client, request_json
from support_agent.models import ScanEvent, TrackingStatus

SERVICE = "fedex"
BASE_URL = "https://apis.fedex.com"
_RETURN_TO_SHIPPER = re.compile(r"return(ing)?\s+to\s+shipper", re.IGNORECASE)


def _place(address: dict[str, Any] | None) -> str:
    a = address or {}
    return ", ".join(
        p for p in (a.get("city"), a.get("stateOrProvinceCode"), a.get("countryCode")) if p
    )


def parse_track_result(payload: dict[str, Any]) -> TrackingStatus:
    results = (payload.get("output") or {}).get("completeTrackResults") or []
    result = ((results[0] if results else {}).get("trackResults") or [None])[0]
    if not result or result.get("error"):
        return TrackingStatus(found=False)

    latest = result.get("latestStatusDetail") or {}
    delivery = result.get("deliveryDetails") or {}
    dates = {d.get("type"): d.get("dateTime") for d in result.get("dateAndTimes") or []}
    scans = result.get("scanEvents") or []

    eta = (
        ((result.get("estimatedDeliveryTimeWindow") or {}).get("window") or {}).get("ends")
        or ((result.get("standardTransitTimeWindow") or {}).get("window") or {}).get("ends")
        or dates.get("ESTIMATED_DELIVERY")
    )
    returning = any(
        s.get("eventType") == "RS"
        or s.get("derivedStatusCode") == "RS"
        or _RETURN_TO_SHIPPER.search(s.get("exceptionDescription") or "")
        or _RETURN_TO_SHIPPER.search(s.get("eventDescription") or "")
        for s in scans
    )
    recent = [
        ScanEvent(
            date=s.get("date"),
            status=s.get("eventDescription"),
            location=_place(s.get("scanLocation")),
            exception=s.get("exceptionDescription") or None,
        )
        for s in scans[:6]
    ]
    had_exception = any(s.get("exceptionCode") for s in scans)
    latest_exception = recent[0].exception if recent else None
    return TrackingStatus(
        found=True,
        tracking_number=(result.get("trackingNumberInfo") or {}).get("trackingNumber"),
        status=latest.get("statusByLocale"),
        status_code=latest.get("derivedCode"),
        current_location=_place(latest.get("scanLocation"))
        or (recent[0].location if recent else None),
        estimated_delivery=eta,
        delivered_at=dates.get("ACTUAL_DELIVERY"),
        received_by=delivery.get("receivedByName"),
        returning_to_shipper=returning,
        had_earlier_exception=had_exception,
        exception_resolved=had_exception and not latest_exception,
        latest_scan_exception=latest_exception,
        recent_scans=recent,
    )


class FedExClient:
    def __init__(self, secrets: Secrets, client: httpx.AsyncClient | None = None) -> None:
        self._client_id = require(secrets.fedex_client_id, "FEDEX_CLIENT_ID")
        self._client_secret = require(secrets.fedex_client_secret, "FEDEX_CLIENT_SECRET")
        self._client = client or new_client()
        self._token: str | None = None
        self._token_expires = 0.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        data = await request_json(
            self._client,
            SERVICE,
            "POST",
            f"{BASE_URL}/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
        )
        self._token = str(data["access_token"])
        self._token_expires = time.monotonic() + int(data.get("expires_in", 3600)) - 60
        return self._token

    async def track(self, tracking_number: str) -> TrackingStatus:
        token = await self._access_token()
        data = await request_json(
            self._client,
            SERVICE,
            "POST",
            f"{BASE_URL}/track/v1/trackingnumbers",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "includeDetailedScans": True,
                "trackingInfo": [{"trackingNumberInfo": {"trackingNumber": tracking_number}}],
            },
        )
        return parse_track_result(data)
