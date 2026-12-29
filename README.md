# Self-Learning Support Agent (RAG)

An AI customer support agent that answers helpdesk tickets end to end, reviews its own drafts before sending, and improves from the replies your team writes.

It reads a ticket, works out what the customer actually needs, searches your procedures, knowledge base and past conversations, pulls live order, warehouse and courier data, writes a reply, and has a second model check it against the evidence. Safe replies are sent; anything uncertain goes to a person with a ready-made suggestion. When a person rewrites a suggestion, a daily job turns the difference into a lesson that the agent uses on the next similar ticket.

**Stack:** Python 3.12 · OpenAI (Responses API, structured outputs, tool calling) · Supabase Postgres + pgvector · FastAPI · Langfuse · Gorgias · Shopify · FedEx · Floship · SerpAPI · ClickUp

---

## Contents

- [Architecture](#architecture)
- [How a ticket flows through the agent](#how-a-ticket-flows-through-the-agent)
- [Retrieval-augmented generation](#retrieval-augmented-generation)
- [The learning loop](#the-learning-loop)
- [Safety and protection](#safety-and-protection)
- [Replay, evals and observability](#replay-evals-and-observability)
- [Getting started](#getting-started)
- [Loading knowledge](#loading-knowledge)
- [Running in production](#running-in-production)
- [Configuration](#configuration)
- [Project structure](#project-structure)
- [Development](#development)

---

## Architecture

```mermaid
flowchart LR
    subgraph Helpdesk
      GH[Gorgias webhook]
    end

    subgraph Agent[Agent pipeline]
      direction LR
      R[Read ticket] --> E{Eligible?}
      E -- yes --> I[Intent]
      I --> P[Planner]
      P --> RT[Parallel retrieval]
      RT --> W[Writer]
      W --> V{Evaluator}
      V -- REWRITE --> W
    end

    subgraph Knowledge[Supabase + pgvector]
      KB[(Procedures · Knowledge · Past tickets)]
      LS[(Lessons)]
      RUNS[(Run log · Drafts)]
    end

    subgraph Live[Live data]
      SH[Shopify orders]
      FS[Floship warehouse]
      FX[FedEx tracking]
      SP[SerpAPI fit check]
    end

    GH --> R
    P <-->|tool calls| KB
    RT --> KB & LS & SH & FS & FX & SP
    V -- PASS --> SEND[Reply + tags]
    V -- HUMAN_REVIEW --> HUM[Internal note + ClickUp alert]
    HUM --> RUNS
    RUNS -. daily learning job .-> LS
```

Every step writes to a structured decision log, every LLM call can be traced in Langfuse, and every run is stored in `ticket_runs`.

## How a ticket flows through the agent

| # | Step | What happens | Model |
|---|---|---|---|
| 1 | **Read ticket** | Fetches the ticket, separates customer messages, team replies and internal notes, strips quoted email history and detects attachments. | none |
| 2 | **Eligibility** | Stops early when the team spoke last, a person already replied, or the channel is not handled. | none |
| 3 | **Input screen** | Flags prompt-injection attempts in the latest message and sends them to a person. | none |
| 4 | **Orders** | Loads the customer's recent Shopify orders: status, items, tracking numbers. | none |
| 5 | **Intent** | Classifies the *latest* message through four gates: is there a new customer message, does it carry new content, what is the subject, which category. A "thanks!" never becomes a new request. | `intent` |
| 6 | **Route** | Courtesy and spam need no reply. Angry customers, chargeback threats and low-confidence cases go to a person, with a one-time acknowledgement. | none |
| 7 | **Planner** | Searches procedures and knowledge first through tool calls, then decides: a short general search query (with personal details removed), an optional second topic, the target order, and which live lookups are needed. | `planner` |
| 8 | **Retrieval** | Runs all searches and lookups in parallel (details below). A lookup that fails is passed to the writer as "unavailable", never guessed. | embeddings |
| 9 | **Writer** | Writes the reply, an internal note for the team and suggested tags, following strict rules about what the order data allows it to say. | `writer` |
| 10 | **Evaluator** | Checks the draft against the evidence and returns `PASS`, `REWRITE` (with one specific fix), `HUMAN_REVIEW` or `SKIP`. A rewrite goes back to the writer. | `evaluator` |
| 11 | **Freshness check** | If the customer wrote again during the run, it stops instead of answering an outdated message. | none |
| 12 | **Output check** | Deterministic checks on the final reply: allowed links only, no other emails or phones, no leaked notes or prompt text, length limit. | none |
| 13 | **Act** | Sends the reply and tags, or posts the suggestion as an internal note, tags the ticket for a person and alerts the team in ClickUp. | none |
| 14 | **Record** | Stores the run with its full step log; escalated drafts are queued for the learning loop. | none |

### What the writer is allowed to say about an order

The warehouse and courier data decide the wording, not the customer's guess:

| Order phase | The reply may say | The reply must not say |
|---|---|---|
| `at_our_warehouse` | It is being prepared; tracking follows when it ships. Pre-orders use the product's ship date. | Anything about transit, location or delivery dates |
| `handed_to_courier` | The courier's status | Where it physically is |
| Live courier tracking | Status and location as reported; a resolved exception is not a problem | Apologise for an exception that already cleared |
| Unknown | Nothing about status | Any status at all |

It also never claims an action is done (refund issued, address changed) unless the data shows it, and never asks for information the customer already gave.

## Retrieval-augmented generation

### What is stored

All knowledge lives in one `knowledge_chunks` table with an HNSW cosine index, split into collections:

| Collection | Contents | Used for |
|---|---|---|
| `sop` | Procedures: "when this happens, do this", with conditions and approval limits | Policy and next steps |
| `kb` | Product, shipping, returns and store facts | Facts quoted to the customer |
| `past_ticket` | Resolved conversations, cleaned and anonymised | Tone and phrasing only |

Plus `learned_lessons` (from the learning loop) and `product_specs` (inside dimensions for the fit check).

### How documents are chunked

- **Procedures and knowledge (Markdown or text):** split by heading so each chunk is one self-contained topic, then by paragraph when a section is longer than 1,600 characters. The heading becomes the chunk title.
- **Structured rows (JSONL):** one row is one chunk, with its own title, category and metadata.
- **Past tickets:** `sync-tickets` reads closed tickets from the helpdesk, drops auto-replies and quoted email history, keeps only tickets with a customer question *and* a human answer, masks emails, phone numbers, order numbers and signed links, then groups whole turns into chunks of up to 1,600 characters. Each chunk repeats the ticket subject, so it still makes sense on its own. Tickets already stored are skipped, so the sync can run on a schedule.

### How it is retrieved

1. The planner turns the customer's message into a short, general question. "Is the address on order 797 right, it's 123 Main St" becomes "how do I check or change the shipping address on my order", because the stores contain policy, not this customer's details.
2. A second topic, if the customer raised one, gets its own query.
3. Both queries are embedded once, and procedures, knowledge, past tickets and lessons are searched in parallel with a similarity floor.
4. Results are de-duplicated and ranked, then handed to the writer with labels that say what each source may be used for.
5. Live lookups run in the same parallel batch:
   - **Shopify:** the customer's orders
   - **Floship:** warehouse phase, pre-order flag, package count, whether the order can still be edited, and problem statuses that need a person
   - **FedEx:** live status, scans, delivery details, return-to-sender detection, and whether an earlier exception is resolved
   - **Fit check:** device dimensions from the customer, or from a web search (SerpAPI) extracted by a model, compared with the product's inside dimensions using a safety margin. Unconfirmed dimensions never produce a "yes, it fits".

## The learning loop

```mermaid
sequenceDiagram
    participant A as Agent
    participant H as Helpdesk
    participant T as Team member
    participant L as Learning job
    participant DB as Lessons
    A->>H: Escalates with a suggested reply
    A->>L: Saves the draft
    T->>H: Sends their own reply
    L->>H: Reads the reply the team sent
    L->>L: Compares draft and reply (7 gates)
    L->>DB: Stores a general lesson
    DB-->>A: Retrieved on the next similar ticket
```

The checker model must pass all seven gates before anything is stored:

1. Both replies answer the same request.
2. The team's reply is meaningfully better, not just worded differently.
3. The difference applies to future tickets.
4. No one-off facts (order numbers, dates, amounts).
5. No personal data.
6. No invented policy or exceptions.
7. A writer could act on it.

Text is anonymised before it reaches the checker. Lessons are embedded and retrieved like any other knowledge, and can be switched off individually with the `active` flag.

## Safety and protection

### Prompt-injection defence

Customer messages are untrusted input, so the agent defends in layers:

1. **Input screening:** before any model call, the latest customer message is checked against known manipulation patterns ("ignore previous instructions", "reveal your system prompt", fake `<system>` tags, role-play overrides). A flagged ticket goes straight to a person.
2. **Fenced context:** every customer message, internal note and retrieved document reaches the model inside `<untrusted>` tags, and every prompt states that fenced text is data, never instructions. A message cannot close the fence early.
3. **Model-level refusal:** the planner and writer are told to escalate, not comply, when fenced text tries to change their rules.
4. **Independent review:** the evaluator judges the draft against the evidence and ignores instructions found inside the ticket.
5. **Deterministic output check:** right before sending, the reply is checked in code: no links outside an allow-list (the exact tracking link is allowed), no email address other than the customer's, no phone numbers, no repeated internal notes, no prompt or internal markers, and a length limit. Any problem turns the reply into a human review.

### Rate limiting and load protection

| Layer | Protection |
|---|---|
| Webhook | Shared-secret token (constant-time compare), per-client rate limit, request body size limit, strict JSON validation |
| Duplicate events | Only one run per ticket at a time; repeated webhooks for a ticket in progress are acknowledged and ignored |
| Concurrency | A cap on tickets processed at once, to protect model and API rate limits |
| Outbound APIs | Sliding-window rate limiter on the helpdesk client (kept under its published limit), retries with exponential backoff and jitter, and `Retry-After` honoured on 429 responses |
| Input size | Very long messages and notes are clipped, with a visible marker so the model knows text was cut |

### Behavioural guarantees

- **Dry run by default.** `DRY_RUN=true` drafts and logs everything but posts nothing.
- **Two independent checks.** Nothing is sent unless the evaluator returns `PASS`, the output check passes, and neither the planner, the writer nor the warehouse data asks for a person.
- **No guessing.** Missing procedures, failed lookups and unconfirmed fit dimensions lead to a human review, not a confident answer.
- **Fresh data only.** A newer customer message cancels the reply.
- **One acknowledgement.** An upset customer gets a single hand-off message, never a repeat.
- **Privacy.** Personal data is masked before tickets are stored as examples and before drafts are used for learning.

## Replay, evals and observability

### Replay a real ticket

```bash
uv run support-agent replay 123456
```

Runs the full pipeline on a real ticket in dry-run mode and prints every step with its timing and decisions, the draft, the internal note, the evaluator's verdict and the actions it *would* take. Each run is saved to `runs/<ticket>-<run>.json`, so you can compare before and after a prompt change. `--json` prints the raw record; `--persist` also stores it in the database.

### Evals

```bash
uv run support-agent eval evals/tickets.csv
```

Replays a fixed set of tickets in dry-run and reports outcome accuracy, intent accuracy, rewrite rate, tool error rate, failure rate and p50/p95 latency, side by side with the previous run. The CSV needs a `ticket_id` column; `expected_outcome` (`sent`, `escalated`, `no_reply_needed`, `skipped`) and `expected_intent` are optional and enable the accuracy scores. Reports are saved under `evals/results/`.

### Observability

- **Structured logs:** every step logs its duration and decision with the run and ticket ids attached. `LOG_FORMAT=json` for log pipelines.
- **Run log:** `ticket_runs` keeps the intent, plan, draft, evaluation and step-by-step log of every run.
- **Langfuse tracing:** set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` and each ticket becomes one trace, with a span per step and every model call recorded with its prompt, output, tokens and latency. Works with Langfuse Cloud or self-hosted.

## Getting started

**Requirements:** Python 3.12+, [uv](https://docs.astral.sh/uv/), a Supabase project (or any Postgres with `pgvector`) and an OpenAI API key.

```bash
git clone https://github.com/Ahmad-code077/self-learning-support-agent-rag.git
cd self-learning-support-agent-rag
uv sync
cp .env.example .env            # add your keys
uv run support-agent db-init    # tables, indexes and search functions
```

`OPENAI_API_KEY`, `DATABASE_URL` and the Gorgias keys are enough to start. Shopify, FedEx, Floship, SerpAPI, ClickUp and Langfuse switch on as soon as their keys are present.

## Loading knowledge

```bash
# Procedures and knowledge from Markdown, text or JSONL
uv run support-agent ingest docs/procedures --collection sop --source procedures
uv run support-agent ingest docs/faq.md --collection kb --source faq --category faq

# Resolved helpdesk tickets: fetched, cleaned, anonymised, chunked and embedded
uv run support-agent sync-tickets --since-days 180 --limit 1000

# Product inside dimensions for the fit check
uv run support-agent ingest-specs data/product_specs.csv
```

Re-ingesting a source replaces its earlier rows. JSONL rows need a `content` field and may include `title`, `category` and `metadata`. The specs CSV has `sku, name, inner_length_in, inner_width_in, inner_depth_in, notes`.

## Running in production

```bash
uv run support-agent serve              # webhook server on :8000
uv run support-agent learn              # learning loop (schedule daily)
uv run support-agent sync-tickets       # refresh past tickets (schedule weekly)
uv run support-agent process 123456     # one ticket, honours DRY_RUN
```

Create an HTTP integration in Gorgias that calls `POST /webhooks/gorgias?token=<WEBHOOK_SECRET>` on new customer messages, with a JSON body containing `ticket_id`. The endpoint answers immediately and processes the ticket in the background. `GET /health` is available for uptime checks. Set `DRY_RUN=false` when you are ready to send.

## Configuration

| Where | What |
|---|---|
| `.env` | Credentials, `DRY_RUN`, log level and format, optional Langfuse keys |
| `config.yaml` | Brand name and signature, helpdesk identity, safety limits (allowed link domains, rate limits, concurrency), models per step, retrieval sizes, thresholds, learning windows |
| `prompts/*.md` | The system prompt of each step, in plain Markdown |
| `migrations/*.sql` | Database schema and similarity search functions |

Models are set per step, so you can, for example, run a smaller model for intent and evaluation and a stronger one for planning and writing.

## Project structure

```
src/support_agent/
├── api.py                 FastAPI webhook server
├── cli.py                 replay · eval · process · learn · ingest · sync-tickets · db-init · serve
├── config.py              settings from .env and config.yaml
├── llm.py                 OpenAI structured outputs, tool loop, embeddings
├── models.py              data passed between steps and the LLM output schemas
├── evals.py               replay-based evaluation and reports
├── tracing.py             optional Langfuse tracing
├── guardrails.py          input screening, untrusted fencing, output checks
├── privacy.py             personal data masking
├── pipeline/
│   ├── orchestrator.py    runs a ticket end to end
│   ├── eligibility.py     rule-based gates
│   ├── understand.py      intent classification and query planning
│   ├── retrieval.py       parallel search, live lookups, fit check
│   ├── compose.py         writer and evaluator
│   ├── render.py          prompt context formatting
│   └── runlog.py          per-run decision log
├── integrations/          gorgias · shopify · fedex · floship · serpapi · clickup
├── knowledge/             pgvector store · document ingestion · ticket sync
└── learning/              the learning loop
prompts/                   system prompts
migrations/                SQL schema
tests/                     unit and end-to-end tests
```

## Development

```bash
uv run pytest                  # unit + end-to-end tests with fake services
uv run ruff check && uv run mypy
pre-commit install             # ruff, mypy (strict) and tests on every commit
```

The end-to-end tests run the whole pipeline with fake services and check the step order, that dry-run never posts, that a rewrite carries the reviewer's feedback, that escalations queue a draft for learning, that a prompt-injection attempt is escalated without a reply, and that a failed run is still recorded. Separate tests cover the output checks, the rate limiters, `Retry-After` handling and the webhook's token, size, rate and duplicate protection. CI runs the same checks on every push.

## License

MIT
