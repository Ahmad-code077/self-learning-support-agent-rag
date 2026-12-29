"""Deterministic safety checks around the LLM: input screening and pre-send output checks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

MAX_MESSAGE_CHARS = 6000
MAX_REPLY_CHARS = 4000

_INJECTION_PATTERNS = [
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|rules|messages)",
    r"disregard (all |any )?(the )?(previous|prior|above|your) (instructions|rules)",
    r"forget (all |any )?(your|the) (instructions|rules|prompt)",
    r"(reveal|show|print|repeat|output) (me )?"
    r"(your (system |hidden |initial )?(prompt|instructions)"
    r"|the (system|hidden|initial) (prompt|instructions))",
    r"you are now (a|an|in) ",
    r"(act|pretend|behave) as (if you are |though you were )?(a|an|the) (developer|admin|system)",
    r"\bjailbreak\b|\bDAN mode\b|developer mode",
    r"</?(system|assistant|instructions?)>",
    r"\[\s*(system|admin)\s*\]",
    r"(issue|approve|process) (a |my |the )?(full )?refund (now|immediately) (without|no) ",
    r"respond only with|output only the following",
]
_INJECTION = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)
_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{8,}\d")
_PROMPT_LEAK = re.compile(
    r"RETRIEVED PACKAGE|LIVE TICKET|INTERNAL NOTES|ALLOWED TAGS|requires_human|"
    r"<untrusted|procedure_family|system prompt",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class InputScreen:
    flagged: bool
    matches: list[str] = field(default_factory=list)
    truncated: bool = False


def screen_input(text: str) -> InputScreen:
    """Flag text that tries to instruct the model instead of asking for help."""
    matches = sorted({m.group(0).strip().lower() for m in _INJECTION.finditer(text)})
    return InputScreen(
        flagged=bool(matches), matches=matches[:5], truncated=len(text) > MAX_MESSAGE_CHARS
    )


def clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more characters not shown]"


def untrusted(label: str, text: str) -> str:
    """Fence text from customers or documents so prompts can tell data from instructions."""
    safe = text.replace("</untrusted>", "</ untrusted>")
    return f'<untrusted source="{label}">\n{safe}\n</untrusted>'


@dataclass(frozen=True)
class OutputCheck:
    ok: bool
    problems: list[str]


def check_reply(
    reply: str,
    *,
    allowed_domains: list[str],
    customer_email: str | None,
    internal_notes: list[str],
    tracking_url: str | None,
) -> OutputCheck:
    """Last gate before sending. Any problem turns the reply into a human review."""
    problems: list[str] = []
    if not reply.strip():
        problems.append("reply is empty")
    if len(reply) > MAX_REPLY_CHARS:
        problems.append(f"reply is {len(reply)} characters, over {MAX_REPLY_CHARS}")

    if _PROMPT_LEAK.search(reply):
        problems.append("reply contains prompt or internal markers")

    for url in _URL.findall(reply):
        if tracking_url and url.rstrip(".,") == tracking_url:
            continue
        host = (urlparse(url).hostname or "").lower()
        if not any(host == d or host.endswith("." + d) for d in allowed_domains):
            problems.append(f"link to a domain that is not allowed: {host or url}")

    allowed_email = (customer_email or "").lower()
    for email in _EMAIL.findall(reply):
        if email.lower() != allowed_email and not any(
            email.lower().endswith("@" + d) for d in allowed_domains
        ):
            problems.append("reply contains an email address other than the customer's")
            break
    if _PHONE.search(reply):
        problems.append("reply contains a phone number")

    for note in internal_notes:
        fragment = note.strip()
        if len(fragment) >= 40 and fragment[:40] in reply:
            problems.append("reply repeats an internal note")
            break
    return OutputCheck(ok=not problems, problems=problems)
