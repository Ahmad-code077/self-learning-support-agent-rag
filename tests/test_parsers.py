from datetime import UTC, datetime, timedelta

from support_agent.config import Helpdesk
from support_agent.integrations.fedex import parse_track_result
from support_agent.integrations.floship import parse_search
from support_agent.integrations.gorgias import GorgiasClient, strip_quoted_reply
from support_agent.integrations.serpapi import search_text
from support_agent.integrations.shopify import parse_order
from support_agent.knowledge.ingest import chunk_markdown
from support_agent.privacy import mask_pii


def test_strip_quoted_reply_cuts_email_history() -> None:
    text = "Where is my order?\n\nOn Mon, Jan 5, 2026 Support wrote:\n> old reply"
    assert strip_quoted_reply(text) == "Where is my order?"


def _gorgias(domains: list[str] | None = None) -> GorgiasClient:
    client = GorgiasClient.__new__(GorgiasClient)
    client.helpdesk = Helpdesk(agent_name="Virtual Assistant", team_email_domains=domains or [])
    return client


def test_parse_ticket_splits_customer_agent_and_notes() -> None:
    raw = {
        "id": 42,
        "subject": "Order status",
        "status": "open",
        "customer": {"name": "Sam Lee", "email": "sam@example.com"},
        "tags": [{"name": "shipping"}],
        "messages": [
            {
                "public": True,
                "from_agent": False,
                "created_datetime": "2026-01-02T10:00:00+00:00",
                "body_text": "Where is my order?",
                "sender": {"name": "Sam Lee", "email": "sam@example.com"},
                "channel": "email",
            },
            {
                "public": False,
                "from_agent": True,
                "created_datetime": "2026-01-02T11:00:00+00:00",
                "body_text": "Checked warehouse",
                "sender": {"name": "Alex"},
            },
            {
                "public": True,
                "from_agent": False,
                "created_datetime": "2026-01-02T12:00:00+00:00",
                "body_text": "Any update?",
                "sender": {"email": "ops@yourstore.com"},
                "channel": "email",
            },
        ],
    }
    ticket = _gorgias(["yourstore.com"]).parse_ticket(raw)
    assert [m.role for m in ticket.conversation] == ["customer", "agent"]
    assert ticket.internal_notes[0].text == "Checked warehouse"
    assert ticket.existing_tags == ["shipping"]
    assert ticket.latest_customer_message is not None
    assert ticket.latest_customer_message.text == "Where is my order?"


def test_floship_pending_approval_too_long_needs_human() -> None:
    created = (datetime.now(UTC) - timedelta(days=5)).isoformat()
    status = parse_search(
        {"results": [{"status": "pending_approval", "create_date": created, "tags": []}]}
    )
    assert status.phase == "at_our_warehouse"
    assert status.needs_human


def test_floship_preorder_pending_is_fine() -> None:
    created = (datetime.now(UTC) - timedelta(days=20)).isoformat()
    status = parse_search(
        {"results": [{"status": "pending_approval", "create_date": created, "tags": ["Pre-Order"]}]}
    )
    assert status.is_preorder and not status.needs_human


def test_floship_fulfilled_with_problem_status() -> None:
    status = parse_search(
        {
            "results": [
                {
                    "status": "fulfilled",
                    "tracking_status": "Lost",
                    "tracking_number": "123",
                    "tracking_url": "u",
                }
            ]
        }
    )
    assert status.phase == "handed_to_courier"
    assert status.needs_human
    assert status.tracking_url == "u"


def test_floship_ambiguous_and_missing() -> None:
    assert parse_search({"results": []}).needs_human
    assert parse_search({"results": [{}, {}]}).needs_human


def test_fedex_resolved_exception_is_not_live() -> None:
    payload = {
        "output": {
            "completeTrackResults": [
                {
                    "trackResults": [
                        {
                            "trackingNumberInfo": {"trackingNumber": "999"},
                            "latestStatusDetail": {
                                "statusByLocale": "On the way",
                                "derivedCode": "IT",
                                "scanLocation": {"city": "Memphis", "stateOrProvinceCode": "TN"},
                            },
                            "scanEvents": [
                                {
                                    "eventDescription": "Departed",
                                    "scanLocation": {"city": "Memphis"},
                                },
                                {
                                    "eventDescription": "Delay",
                                    "exceptionCode": "08",
                                    "exceptionDescription": "Weather delay",
                                },
                            ],
                        }
                    ]
                }
            ]
        }
    }
    status = parse_track_result(payload)
    assert status.found and status.had_earlier_exception and status.exception_resolved
    assert status.latest_scan_exception is None
    assert status.current_location == "Memphis, TN"


def test_fedex_return_to_shipper_detected() -> None:
    payload = {
        "output": {
            "completeTrackResults": [
                {
                    "trackResults": [
                        {
                            "scanEvents": [
                                {"eventDescription": "Returning to shipper", "eventType": "RS"}
                            ],
                        }
                    ]
                }
            ]
        }
    }
    assert parse_track_result(payload).returning_to_shipper


def test_fedex_not_found() -> None:
    assert not parse_track_result({"output": {}}).found


def test_shopify_order_parse() -> None:
    order = parse_order(
        {
            "name": "#1001",
            "createdAt": "2026-01-01T00:00:00Z",
            "displayFulfillmentStatus": "FULFILLED",
            "fulfillments": [{"trackingInfo": [{"number": "777"}]}],
            "lineItems": {"nodes": [{"name": "Daypack", "sku": "DP-1", "quantity": 2}]},
            "shippingAddress": {"city": "Austin", "country": "United States", "address2": ""},
        }
    )
    assert order.order_number == "1001"
    assert order.tracking_numbers == ["777"]
    assert order.lines[0].quantity == 2
    assert not order.has_secondary_address_line


def test_serpapi_text_flattening() -> None:
    text = search_text(
        {
            "answer_box": {"answer": "12.3 x 8.1 x 0.6 in"},
            "organic_results": [{"title": "Specs", "snippet": "Weighs 3 lb"}],
        }
    )
    assert "12.3 x 8.1" in text and "Weighs 3 lb" in text


def test_chunk_markdown_by_heading() -> None:
    chunks = chunk_markdown("# Returns\nReturn within 30 days.\n\n# Shipping\nShips in 2 days.")
    assert [c[0] for c in chunks] == ["Returns", "Shipping"]


def test_mask_pii() -> None:
    masked = mask_pii("Email jo@x.com or call +1 (555) 123-4567 about #10023")
    assert "jo@x.com" not in masked and "555" not in masked and "10023" not in masked
