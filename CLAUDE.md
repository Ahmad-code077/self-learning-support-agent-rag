# CLAUDE.md

Context for AI assistants working in this repo.

## What this is

A self-learning customer support agent: helpdesk ticket in, grounded reply (or human hand-off) out, plus a daily loop that learns from replies people write. Python 3.12, OpenAI Responses API, Supabase Postgres + pgvector, FastAPI. Public repo.

## Commands

```bash
uv sync                                   # install
uv run pytest                             # tests (no network, no DB)
uv run ruff format && uv run ruff check   # format + lint
uv run mypy                               # strict typing
pre-commit run --all-files                # the full gate; must pass before handing off
uv run support-agent replay <ticket_id>   # dry-run a real ticket (needs .env)
uv run support-agent eval evals/tickets.csv
```

## Layout

- `src/support_agent/pipeline/orchestrator.py`: the end-to-end flow. Start here.
- `pipeline/understand.py` (intent + planner with tool calls), `retrieval.py` (parallel search, live lookups, fit check), `compose.py` (writer + evaluator), `eligibility.py` (rules, no LLM).
- `integrations/`: one async client per service. Each takes `Secrets` and an optional `httpx.AsyncClient` for tests. Pure parsing functions (`parse_*`) are separate from HTTP so they can be unit tested.
- `knowledge/store.py`: all SQL. Vectors are passed as text literals with `::vector` casts (no pgvector adapter), so it works on a fresh database and behind Supabase's pooler.
- `models.py`: every structured LLM output is a Pydantic model here, parsed with `responses.parse(text_format=...)`.
- `prompts/*.md`: system prompts. `{brand}` and `{signature}` are filled from `config.yaml`.

## Conventions

- Secrets only in `.env` (`config.Secrets`); everything else in `config.yaml` (`config.AppConfig`). Do not add env vars for non-secret settings.
- Optional integrations: constructing a client raises `ConfigError` when its keys are missing, and `services.build_services` turns that into `None`. Pipeline code must handle `None` and report the lookup as unavailable.
- Every pipeline step runs inside `run.step("name")` and records what it decided in the yielded dict. This feeds logs, `ticket_runs`, replay output and Langfuse spans. Keep step names stable: tests assert the order.
- A failed lookup is reported to the writer, never guessed. Anything uncertain escalates to a person.
- Never post to the helpdesk when `dry_run` is true. `test_dry_run_replay_never_posts` guards this.
- Untrusted text (customer messages, notes, retrieved docs) must go through `guardrails.untrusted()` before it reaches a prompt. New outbound content paths must pass `guardrails.check_reply`.
- Outbound HTTP goes through `integrations/http.request_json` (retries, `Retry-After`, optional `RateLimiter`).
- Mask personal data (`privacy.mask_pii`) before storing ticket text or sending it to the lesson checker.
- Comments only for a non-obvious why or a trap. No narration.

## Rules for this repo

- No real customer data, company names, people's names, emails or IDs anywhere in code, prompts, tests, fixtures, docs or commit messages. Use generic examples ("Your Store", `example.com`).
- Keep it simple: no new abstraction layers or frameworks unless a feature needs them.
- Add or update tests with every behaviour change; run `pre-commit run --all-files` until it passes.
- Schema changes go in a new numbered file in `migrations/` and must be re-runnable (`if not exists`, `create or replace`).
