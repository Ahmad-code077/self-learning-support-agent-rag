"""Per-run decision log: every step's duration and key result, for logs, storage and replay."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from support_agent import tracing
from support_agent.logging import get_logger

log = get_logger("pipeline")


@dataclass
class RunLog:
    ticket_id: int
    dry_run: bool
    run_id: UUID = field(default_factory=uuid4)
    steps: list[dict[str, Any]] = field(default_factory=list)

    @contextmanager
    def step(self, name: str) -> Iterator[dict[str, Any]]:
        """Time a step; the caller fills the yielded dict with what was decided."""
        details: dict[str, Any] = {}
        start = time.perf_counter()
        status = "ok"
        span = tracing.span(name)
        span.__enter__()
        try:
            yield details
        except Exception as exc:
            status = "error"
            details["error"] = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            entry = {
                "step": name,
                "status": status,
                "duration_ms": round((time.perf_counter() - start) * 1000),
                **details,
            }
            self.steps.append(entry)
            (log.error if status == "error" else log.info)("step", **entry)
            tracing.annotate(**entry)
            span.__exit__(None, None, None)
