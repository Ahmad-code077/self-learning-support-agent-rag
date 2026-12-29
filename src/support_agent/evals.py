"""Replay a fixed set of tickets in dry-run and score the agent, so changes can be compared."""

from __future__ import annotations

import csv
import json
import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from support_agent.pipeline.orchestrator import RunResult, process_ticket
from support_agent.services import Services


@dataclass
class EvalCase:
    ticket_id: int
    expected_outcome: str | None = None
    expected_intent: str | None = None


@dataclass
class EvalReport:
    created_at: str
    cases: int
    outcomes: dict[str, int]
    verdicts: dict[str, int]
    outcome_accuracy: float | None
    intent_accuracy: float | None
    rewrite_rate: float
    tool_error_rate: float
    failure_rate: float
    p50_seconds: float
    p95_seconds: float
    mismatches: list[dict[str, Any]] = field(default_factory=list)


def load_cases(path: Path) -> list[EvalCase]:
    """CSV with a `ticket_id` column and optional `expected_outcome`, `expected_intent`."""
    with path.open(newline="", encoding="utf-8") as fh:
        return [
            EvalCase(
                ticket_id=int(row["ticket_id"]),
                expected_outcome=(row.get("expected_outcome") or "").strip() or None,
                expected_intent=(row.get("expected_intent") or "").strip() or None,
            )
            for row in csv.DictReader(fh)
            if (row.get("ticket_id") or "").strip()
        ]


def _accuracy(pairs: Sequence[tuple[str | None, str | None]]) -> float | None:
    scored = [(exp, got) for exp, got in pairs if exp]
    if not scored:
        return None
    return round(sum(exp == got for exp, got in scored) / len(scored), 3)


def build_report(cases: list[EvalCase], results: list[RunResult]) -> EvalReport:
    durations = [sum(s["duration_ms"] for s in r.log.steps) / 1000 for r in results]
    writes = [sum(1 for s in r.log.steps if s["step"] == "write") for r in results]
    outcome_pairs = [
        (c.expected_outcome, r.outcome.value) for c, r in zip(cases, results, strict=True)
    ]
    intent_pairs = [
        (c.expected_intent, r.intent.intent if r.intent else None)
        for c, r in zip(cases, results, strict=True)
    ]
    mismatches = [
        {
            "ticket_id": c.ticket_id,
            "expected": c.expected_outcome,
            "got": r.outcome.value,
            "reason": r.reason or r.error,
        }
        for c, r in zip(cases, results, strict=True)
        if c.expected_outcome and c.expected_outcome != r.outcome.value
    ]
    n = max(len(results), 1)
    return EvalReport(
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        cases=len(results),
        outcomes=dict(Counter(r.outcome.value for r in results)),
        verdicts=dict(Counter(r.evaluation.verdict.value for r in results if r.evaluation)),
        outcome_accuracy=_accuracy(outcome_pairs),
        intent_accuracy=_accuracy(intent_pairs),
        rewrite_rate=round(sum(w > 1 for w in writes) / n, 3),
        tool_error_rate=round(
            sum(bool(r.package and r.package.tool_errors) for r in results) / n, 3
        ),
        failure_rate=round(sum(r.outcome.value == "failed" for r in results) / n, 3),
        p50_seconds=round(statistics.median(durations), 2) if durations else 0.0,
        p95_seconds=round(sorted(durations)[int(0.95 * (len(durations) - 1))], 2)
        if durations
        else 0.0,
        mismatches=mismatches,
    )


async def run_eval(svc: Services, cases: list[EvalCase]) -> EvalReport:
    results = [
        await process_ticket(svc, case.ticket_id, dry_run=True, persist=False) for case in cases
    ]
    return build_report(cases, results)


def save_report(report: EvalReport, out_dir: Path) -> tuple[Path, EvalReport | None]:
    """Write the report and return the previous one for comparison, if any."""
    out_dir.mkdir(parents=True, exist_ok=True)
    previous_files = sorted(out_dir.glob("eval-*.json"))
    previous = (
        EvalReport(**json.loads(previous_files[-1].read_text(encoding="utf-8")))
        if previous_files
        else None
    )
    stamp = report.created_at.replace(":", "").replace("-", "")
    path = out_dir / f"eval-{stamp}.json"
    path.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
    return path, previous
