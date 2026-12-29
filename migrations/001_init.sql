-- Schema for Supabase (or any Postgres 15+ with pgvector).
-- Run once: psql "$DATABASE_URL" -f migrations/001_init.sql

create extension if not exists vector;

-- Knowledge the agent retrieves from. One table, split by collection:
--   sop          procedures and policy rules ("when X, do Y")
--   kb           product and store facts (FAQ, shipping, returns)
--   past_ticket  resolved conversations, used for tone and phrasing
create table if not exists knowledge_chunks (
    id          bigint generated always as identity primary key,
    collection  text not null check (collection in ('sop', 'kb', 'past_ticket')),
    source      text not null,
    title       text,
    category    text,
    content     text not null,
    metadata    jsonb not null default '{}'::jsonb,
    embedding   vector(1536) not null,
    created_at  timestamptz not null default now()
);

create index if not exists knowledge_chunks_collection_idx on knowledge_chunks (collection);
create index if not exists knowledge_chunks_ticket_idx
    on knowledge_chunks ((metadata->>'ticket_id')) where collection = 'past_ticket';
create index if not exists knowledge_chunks_embedding_idx
    on knowledge_chunks using hnsw (embedding vector_cosine_ops);

-- Product dimensions used by the fit check (inside measurements, inches).
create table if not exists product_specs (
    sku              text primary key,
    name             text not null,
    inner_length_in  numeric not null,
    inner_width_in   numeric not null,
    inner_depth_in   numeric not null,
    notes            text
);

-- Every pipeline run, with its full decision log. Powers replay comparisons and audits.
create table if not exists ticket_runs (
    id            uuid primary key,
    ticket_id     bigint not null,
    dry_run       boolean not null,
    outcome       text not null,
    intent        jsonb,
    plan          jsonb,
    draft         jsonb,
    evaluation    jsonb,
    steps         jsonb not null default '[]'::jsonb,
    error         text,
    created_at    timestamptz not null default now()
);

create index if not exists ticket_runs_ticket_idx on ticket_runs (ticket_id, created_at desc);

-- Learning loop. A draft is stored for every live run; the daily job later pairs it
-- with the reply a person actually sent and turns the difference into a lesson.
create table if not exists reply_drafts (
    id                bigint generated always as identity primary key,
    run_id            uuid not null references ticket_runs (id),
    ticket_id         bigint not null,
    intent            text,
    customer_message  text not null,
    draft_reply       text not null,
    sent_by_ai        boolean not null,
    status            text not null default 'pending'
                      check (status in ('pending', 'learned', 'rejected', 'no_human_reply')),
    created_at        timestamptz not null default now(),
    processed_at      timestamptz
);

create index if not exists reply_drafts_pending_idx on reply_drafts (status, created_at);

create table if not exists learned_lessons (
    id               bigint generated always as identity primary key,
    draft_id         bigint references reply_drafts (id),
    topic            text not null,
    situation        text not null,
    lesson           text not null,
    example_reply    text,
    embedding        vector(1536) not null,
    active           boolean not null default true,
    created_at       timestamptz not null default now()
);

create index if not exists learned_lessons_embedding_idx
    on learned_lessons using hnsw (embedding vector_cosine_ops);

-- Similarity search helpers, callable from SQL or Supabase RPC.
create or replace function match_knowledge(
    query_embedding vector(1536),
    match_collection text,
    match_count int default 5,
    min_similarity float default 0.0
)
returns table (id bigint, source text, title text, category text, content text,
               metadata jsonb, similarity float)
language sql stable
as $$
    select k.id, k.source, k.title, k.category, k.content, k.metadata,
           1 - (k.embedding <=> query_embedding) as similarity
    from knowledge_chunks k
    where k.collection = match_collection
      and 1 - (k.embedding <=> query_embedding) >= min_similarity
    order by k.embedding <=> query_embedding
    limit match_count;
$$;

create or replace function match_lessons(
    query_embedding vector(1536),
    match_count int default 3,
    min_similarity float default 0.0
)
returns table (id bigint, topic text, situation text, lesson text, example_reply text,
               similarity float)
language sql stable
as $$
    select l.id, l.topic, l.situation, l.lesson, l.example_reply,
           1 - (l.embedding <=> query_embedding) as similarity
    from learned_lessons l
    where l.active
      and 1 - (l.embedding <=> query_embedding) >= min_similarity
    order by l.embedding <=> query_embedding
    limit match_count;
$$;
