"""Optional Langfuse tracing, active when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from functools import cache
from typing import Any

from openai import AsyncOpenAI


def configure(public_key: str | None, secret_key: str | None, base_url: str | None) -> None:
    """Expose settings read from .env to the Langfuse SDK, which reads os.environ."""
    for name, value in (
        ("LANGFUSE_PUBLIC_KEY", public_key),
        ("LANGFUSE_SECRET_KEY", secret_key),
        ("LANGFUSE_BASE_URL", base_url),
    ):
        if value:
            os.environ.setdefault(name, value)


def enabled() -> bool:
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def openai_client(api_key: str) -> AsyncOpenAI:
    """OpenAI client; the Langfuse drop-in records every call as a generation when enabled."""
    if enabled():
        from langfuse.openai import AsyncOpenAI as TracedAsyncOpenAI  # type: ignore[attr-defined]

        client: AsyncOpenAI = TracedAsyncOpenAI(api_key=api_key)
        return client
    return AsyncOpenAI(api_key=api_key)


@cache
def _client() -> Any:
    from langfuse import get_client

    return get_client()


@contextmanager
def trace(name: str, *, session_id: str, metadata: dict[str, Any]) -> Iterator[None]:
    """Root observation for one ticket run; spans and LLM calls nest under it."""
    if not enabled():
        yield
        return
    from langfuse import propagate_attributes

    with (
        _client().start_as_current_observation(name=name, as_type="agent", metadata=metadata),
        propagate_attributes(session_id=session_id, trace_name=name),
    ):
        yield


def span(name: str) -> Any:
    if not enabled():
        return nullcontext()
    return _client().start_as_current_observation(name=name, as_type="span")


def annotate(**output: Any) -> None:
    if enabled():
        _client().update_current_span(output=output)


def flush() -> None:
    if enabled():
        _client().flush()
