"""Data passed between pipeline steps, and the structured outputs the LLM must return."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- ticket and orders


class Message(BaseModel):
    role: Literal["customer", "agent"]
    author: str
    text: str
    created_at: datetime
    has_attachment: bool = False
    image_urls: list[str] = Field(default_factory=list)


class InternalNote(BaseModel):
    author: str
    text: str
    created_at: datetime


class TicketContext(BaseModel):
    ticket_id: int
    subject: str
    status: str
    channel: str
    customer_name: str
    customer_email: str | None
    conversation: list[Message]
    internal_notes: list[InternalNote]
    existing_tags: list[str]

    @property
    def latest_customer_message(self) -> Message | None:
        return next((m for m in reversed(self.conversation) if m.role == "customer"), None)

    @property
    def last_public_message(self) -> Message | None:
        return self.conversation[-1] if self.conversation else None


class OrderLine(BaseModel):
    name: str
    sku: str | None = None
    quantity: int = 1


class Order(BaseModel):
    order_number: str
    created_at: datetime | None = None
    financial_status: str | None = None
    fulfillment_status: str | None = None
    cancelled_at: datetime | None = None
    tracking_numbers: list[str] = Field(default_factory=list)
    shipping_country: str | None = None
    shipping_city: str | None = None
    has_secondary_address_line: bool = False
    lines: list[OrderLine] = Field(default_factory=list)
    total_price: str | None = None


class WarehouseStatus(BaseModel):
    """What the warehouse knows about an order before and at hand-off to the courier."""

    found: bool
    phase: Literal["at_our_warehouse", "handed_to_courier", "cancelled", "unknown"] = "unknown"
    status: str | None = None
    tracking_status: str | None = None
    tracking_number: str | None = None
    tracking_url: str | None = None
    courier: str | None = None
    package_count: int = 1
    is_editable: bool | None = None
    is_preorder: bool = False
    created_at: datetime | None = None
    needs_human: bool = False
    reason: str | None = None


class ScanEvent(BaseModel):
    date: str | None = None
    status: str | None = None
    location: str | None = None
    exception: str | None = None


class TrackingStatus(BaseModel):
    found: bool
    carrier: str = "fedex"
    tracking_number: str | None = None
    status: str | None = None
    status_code: str | None = None
    current_location: str | None = None
    estimated_delivery: str | None = None
    delivered_at: str | None = None
    received_by: str | None = None
    returning_to_shipper: bool = False
    had_earlier_exception: bool = False
    exception_resolved: bool = False
    latest_scan_exception: str | None = None
    recent_scans: list[ScanEvent] = Field(default_factory=list)


class FitResult(BaseModel):
    checked: bool
    confirmed: bool = False
    facts: str


class KnowledgeHit(BaseModel):
    id: int
    title: str | None = None
    category: str | None = None
    content: str
    similarity: float


class Lesson(BaseModel):
    id: int
    topic: str
    situation: str
    lesson: str
    example_reply: str | None = None
    similarity: float


# ---------------------------------------------------------------- LLM structured outputs


class Category(StrEnum):
    SHIPPING_DELIVERY = "shipping_delivery"
    RETURNS_REFUNDS = "returns_refunds"
    PRODUCT_ISSUE = "product_issue"
    PRODUCT_QUESTION = "product_question"
    DUTIES_TAXES = "duties_taxes"
    COURTESY_REPLY = "courtesy_reply"
    HUMAN_ESCALATION = "human_escalation"
    OTHER = "other"


class IntentResult(BaseModel):
    subject: str = Field(description="What the latest message is about, in a few words.")
    related: bool = Field(description="True if the latest message raises something new to act on.")
    category: Category
    intent: str
    confidence: float = Field(ge=0, le=1)


class Classification(BaseModel):
    procedure_family: str
    intent: str
    kb_category: str
    issue_summary: str


class FitRequest(BaseModel):
    needed: bool
    device_model: str
    product_sku: str
    customer_length_in: float
    customer_width_in: float
    customer_thickness_in: float


class QueryPlan(BaseModel):
    search_query: str = Field(description="Short general topic question, no customer specifics.")
    sub_query: str = Field(description="Second distinct topic, or empty string.")
    classification: Classification
    order_number: str = Field(description="Target order number without '#', or empty string.")
    tracking_number: str = Field(description="Tracking number to look up, or empty string.")
    lookup_warehouse: bool
    lookup_carrier: bool
    requires_human: bool
    human_reason: str
    fit: FitRequest


class DraftReply(BaseModel):
    message_to_send: str
    internal_note: str
    suggested_tags: list[str]
    requires_human: bool
    human_reason: str


class Verdict(StrEnum):
    PASS = "PASS"
    REWRITE = "REWRITE"
    HUMAN_REVIEW = "HUMAN_REVIEW"
    SKIP = "SKIP"


class EvaluationIssue(BaseModel):
    category: Literal[
        "eligibility",
        "latest_message",
        "grounding",
        "repeated_question",
        "policy",
        "human_check",
        "tone",
    ]
    draft_excerpt: str
    finding: str


class Evaluation(BaseModel):
    verdict: Verdict
    reason: str
    issues: list[EvaluationIssue]
    next_step: str


class DeviceDimensions(BaseModel):
    found: bool
    length_in: float
    width_in: float
    thickness_in: float
    confidence: Literal["high", "medium", "low"]
    reason: str


class LessonCheck(BaseModel):
    """Gates a human/AI reply pair must pass before it becomes a reusable lesson."""

    same_question: bool = Field(description="Both replies answer the same customer request.")
    human_reply_is_better: bool = Field(description="The human reply differs in a meaningful way.")
    generalizable: bool = Field(description="The difference applies to future, similar tickets.")
    no_one_off_facts: bool = Field(description="Lesson holds no order-specific facts or dates.")
    no_personal_data: bool = Field(description="Lesson holds no names, emails, phones, addresses.")
    policy_consistent: bool = Field(description="Lesson does not invent policy or exceptions.")
    actionable: bool = Field(description="Lesson tells a writer what to do differently.")
    topic: str
    situation: str = Field(description="When this lesson applies, in one sentence.")
    lesson: str = Field(description="What to do, in one or two sentences.")
    example_reply: str = Field(description="Short generic example in the human's style.")

    @property
    def passed(self) -> bool:
        return all(
            (
                self.same_question,
                self.human_reply_is_better,
                self.generalizable,
                self.no_one_off_facts,
                self.no_personal_data,
                self.policy_consistent,
                self.actionable,
            )
        )
