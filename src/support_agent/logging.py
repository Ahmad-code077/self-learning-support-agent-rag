"""Structured logging. Every line carries the run and ticket ids bound by the pipeline."""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog


def configure_logging(level: str = "INFO", fmt: str = "console") -> None:
    renderer: Any = (
        structlog.processors.JSONRenderer()
        if fmt == "json"
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]


@contextmanager
def log_step(log: Any, step: str, **fields: Any) -> Iterator[dict[str, Any]]:
    """Log a pipeline step with its duration; callers add result fields to the yielded dict."""
    result: dict[str, Any] = {}
    start = time.perf_counter()
    log.info("step.start", step=step, **fields)
    try:
        yield result
    except Exception:
        log.exception(
            "step.failed", step=step, duration_ms=round((time.perf_counter() - start) * 1000)
        )
        raise
    log.info(
        "step.done",
        step=step,
        duration_ms=round((time.perf_counter() - start) * 1000),
        **result,
    )
