"""Command line: replay a ticket, process live, serve the webhook, ingest knowledge, learn."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from support_agent.config import PROJECT_ROOT, ConfigError, get_settings
from support_agent.evals import load_cases, run_eval, save_report
from support_agent.knowledge.ingest import load_documents, load_product_specs
from support_agent.knowledge.tickets import sync_tickets
from support_agent.learning.loop import run_learning
from support_agent.logging import configure_logging
from support_agent.pipeline.orchestrator import RunResult, process_ticket
from support_agent.services import Services, build_services

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
console = Console()
RUNS_DIR = PROJECT_ROOT / "runs"


def _run[T](fn: Callable[[Services], Awaitable[T]]) -> T:
    settings = get_settings()
    configure_logging(settings.secrets.log_level, settings.secrets.log_format)

    async def main() -> T:
        async with build_services(settings) as svc:
            return await fn(svc)

    try:
        return asyncio.run(main())
    except ConfigError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc


@app.command()
def replay(
    ticket_id: int,
    persist: Annotated[bool, typer.Option(help="Also store the run in ticket_runs.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the raw run record.")] = False,
) -> None:
    """Run the whole pipeline on a real ticket in dry-run mode. Nothing is posted."""
    result = _run(lambda svc: process_ticket(svc, ticket_id, dry_run=True, persist=persist))
    path = _save_run_file(result)
    if as_json:
        console.print_json(json.dumps(result.record(), default=str))
    else:
        _print_run(result)
    console.print(f"[dim]Run saved to {path}[/dim]")


@app.command()
def process(ticket_id: int) -> None:
    """Process a ticket for real, honouring DRY_RUN from the environment."""
    dry_run = get_settings().secrets.dry_run
    result = _run(lambda svc: process_ticket(svc, ticket_id, dry_run=dry_run))
    _print_run(result)


@app.command()
def learn() -> None:
    """Turn the team's replies on escalated tickets into lessons."""
    report = _run(run_learning)
    console.print(
        f"checked {report.checked} · learned {report.learned} · rejected {report.rejected} · "
        f"waiting {report.waiting} · no human reply {report.no_human_reply}"
    )
    for lesson in report.lessons:
        console.print(f"  + {lesson}")


@app.command()
def ingest(
    path: Path,
    collection: Annotated[Literal["sop", "kb", "past_ticket"], typer.Option()],
    source: Annotated[str, typer.Option(help="Name for this batch, e.g. faq-page.")],
    category: Annotated[str | None, typer.Option()] = None,
    replace: Annotated[bool, typer.Option(help="Delete earlier rows from this source.")] = True,
) -> None:
    """Embed .md/.txt/.jsonl files into a knowledge collection."""
    rows = load_documents(path, source, category)
    if not rows:
        raise typer.BadParameter(f"no .md, .txt or .jsonl content under {path}")

    async def go(svc: Services) -> int:
        for start in range(0, len(rows), 64):
            batch = rows[start : start + 64]
            vectors = await svc.llm.embed([f"{r['title'] or ''}\n{r['content']}" for r in batch])
            for row, vector in zip(batch, vectors, strict=True):
                row["embedding"] = vector
        return await svc.store.insert_chunks(collection, rows, source if replace else None)

    console.print(f"Stored {_run(go)} chunks in '{collection}' from source '{source}'.")


@app.command("sync-tickets")
def sync_tickets_cmd(
    limit: Annotated[int, typer.Option(help="Stop after this many new tickets.")] = 500,
    since_days: Annotated[int, typer.Option(help="Only tickets updated in this window.")] = 180,
    view_id: Annotated[int | None, typer.Option(help="Gorgias view to read from.")] = None,
) -> None:
    """Pull closed helpdesk tickets, clean and mask them, chunk, embed into past_ticket."""
    report = _run(
        lambda svc: sync_tickets(svc, limit=limit, since_days=since_days, view_id=view_id)
    )
    console.print(
        f"scanned {report.scanned} · ingested {report.ingested} ({report.chunks} chunks) · "
        f"already stored {report.skipped_existing} · unusable {report.skipped_unusable} · "
        f"errors {len(report.errors)}"
    )


@app.command("eval")
def eval_cmd(
    cases_csv: Annotated[
        Path, typer.Argument(help="CSV: ticket_id[,expected_outcome,expected_intent]")
    ],
    out_dir: Annotated[Path, typer.Option()] = PROJECT_ROOT / "evals" / "results",
) -> None:
    """Replay a ticket set in dry-run and report outcome, accuracy, rewrite rate and latency."""
    cases = load_cases(cases_csv)
    report = _run(lambda svc: run_eval(svc, cases))
    path, previous = save_report(report, out_dir)

    table = Table("metric", "this run", "previous")
    rows = [
        ("cases", report.cases, previous.cases if previous else None),
        (
            "outcome accuracy",
            report.outcome_accuracy,
            previous.outcome_accuracy if previous else None,
        ),
        ("intent accuracy", report.intent_accuracy, previous.intent_accuracy if previous else None),
        ("rewrite rate", report.rewrite_rate, previous.rewrite_rate if previous else None),
        ("tool error rate", report.tool_error_rate, previous.tool_error_rate if previous else None),
        ("failure rate", report.failure_rate, previous.failure_rate if previous else None),
        ("p50 seconds", report.p50_seconds, previous.p50_seconds if previous else None),
        ("p95 seconds", report.p95_seconds, previous.p95_seconds if previous else None),
    ]
    for name, now, before in rows:
        table.add_row(name, str(now), "-" if before is None else str(before))
    console.print(table)
    console.print(f"outcomes {report.outcomes} · verdicts {report.verdicts}")
    for miss in report.mismatches:
        console.print(f"  ✗ {miss['ticket_id']}: expected {miss['expected']}, got {miss['got']}")
    console.print(f"[dim]Report saved to {path}[/dim]")


@app.command("ingest-specs")
def ingest_specs(csv_path: Path) -> None:
    """Load product inside-dimensions (CSV) used by the fit check."""
    rows = load_product_specs(csv_path)
    count = _run(lambda svc: svc.store.upsert_product_specs(rows))
    console.print(f"Upserted {count} product specs.")


@app.command("db-init")
def db_init() -> None:
    """Apply the SQL migrations to DATABASE_URL."""

    async def go(svc: Services) -> list[str]:
        applied = []
        for file in sorted((PROJECT_ROOT / "migrations").glob("*.sql")):
            await svc.store.apply_migration(file.read_text(encoding="utf-8"))
            applied.append(file.name)
        return applied

    console.print("Applied: " + ", ".join(_run(go)))


@app.command()
def serve(
    host: str = "0.0.0.0",
    port: int = 8000,
) -> None:
    """Start the webhook server."""
    import uvicorn

    uvicorn.run("support_agent.api:app", host=host, port=port)


# ---------------------------------------------------------------- output


def _save_run_file(result: RunResult) -> Path:
    RUNS_DIR.mkdir(exist_ok=True)
    path = RUNS_DIR / f"{result.log.ticket_id}-{result.log.run_id}.json"
    record: dict[str, Any] = result.record()
    record["package"] = result.package.summary() if result.package else None
    record["actions"] = result.actions
    record["reason"] = result.reason
    path.write_text(json.dumps(record, indent=2, default=_jsonable), encoding="utf-8")
    return path


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return str(value)


def _print_run(r: RunResult) -> None:
    color = {"sent": "green", "escalated": "yellow", "failed": "red"}.get(r.outcome.value, "cyan")
    mode = "DRY RUN" if r.log.dry_run else "LIVE"
    console.print(
        Panel(
            f"[bold]{r.outcome.value.upper()}[/bold] · {r.reason or r.error or ''}",
            title=f"Ticket {r.log.ticket_id} · {mode}",
            border_style=color,
        )
    )

    table = Table("step", "ms", "details", show_lines=False, expand=True)
    for s in r.log.steps:
        details = {k: v for k, v in s.items() if k not in {"step", "duration_ms", "status"}}
        style = "red" if s["status"] == "error" else None
        table.add_row(s["step"], str(s["duration_ms"]), _short(details), style=style)
    console.print(table)

    if r.draft:
        console.print(Panel(r.draft.message_to_send, title="Draft reply", border_style="blue"))
        if r.draft.internal_note:
            console.print(Panel(r.draft.internal_note, title="Internal note", border_style="dim"))
    if r.evaluation:
        issues = "\n".join(f"- [{i.category}] {i.finding}" for i in r.evaluation.issues)
        console.print(
            Panel(
                f"{r.evaluation.verdict.value}: {r.evaluation.reason}\n{issues}".strip(),
                title="Evaluator",
                border_style="magenta",
            )
        )
    for action in r.actions:
        console.print(f"→ {action}")


def _short(details: dict[str, Any], limit: int = 220) -> str:
    text = ", ".join(f"{k}={v}" for k, v in details.items())
    return text if len(text) <= limit else text[: limit - 1] + "…"


if __name__ == "__main__":
    app()
