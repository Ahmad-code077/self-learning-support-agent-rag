"""Postgres + pgvector access (Supabase or any Postgres with the `vector` extension)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

from support_agent.models import KnowledgeHit, Lesson

Collection = Literal["sop", "kb", "past_ticket"]


def _vec(embedding: Sequence[float]) -> str:
    # Sent as a text literal and cast in SQL, so no adapter is needed and a connection
    # opened before the extension existed still works.
    return "[" + ",".join(f"{x:.7g}" for x in embedding) + "]"


class Store:
    def __init__(self, database_url: str) -> None:
        # prepare_threshold=None keeps it working behind Supabase's transaction pooler.
        self._pool = AsyncConnectionPool[AsyncConnection[DictRow]](
            database_url,
            connection_class=AsyncConnection[DictRow],
            min_size=1,
            max_size=5,
            open=False,
            kwargs={"prepare_threshold": None, "row_factory": dict_row},
        )

    async def open(self) -> None:
        await self._pool.open(wait=True, timeout=15)

    async def close(self) -> None:
        await self._pool.close()

    # ------------------------------------------------------------ retrieval

    async def search(
        self, collection: Collection, embedding: list[float], k: int, min_similarity: float
    ) -> list[KnowledgeHit]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select id, title, category, content, similarity "
                "from match_knowledge(%s::vector, %s, %s, %s)",
                (_vec(embedding), collection, k, min_similarity),
            )
            return [KnowledgeHit(**row) for row in await cur.fetchall()]

    async def search_lessons(
        self, embedding: list[float], k: int, min_similarity: float
    ) -> list[Lesson]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select id, topic, situation, lesson, example_reply, similarity "
                "from match_lessons(%s::vector, %s, %s)",
                (_vec(embedding), k, min_similarity),
            )
            return [Lesson(**row) for row in await cur.fetchall()]

    async def product_spec(self, sku: str) -> dict[str, Any] | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select sku, name, inner_length_in, inner_width_in, inner_depth_in, notes "
                "from product_specs where lower(sku) = lower(%s) or lower(name) = lower(%s)",
                (sku, sku),
            )
            row: dict[str, Any] | None = await cur.fetchone()
            return row

    # ------------------------------------------------------------ ingestion

    async def insert_chunks(
        self, collection: Collection, rows: Sequence[dict[str, Any]], replace_source: str | None
    ) -> int:
        async with self._pool.connection() as conn, conn.transaction():
            if replace_source:
                await conn.execute(
                    "delete from knowledge_chunks where collection = %s and source = %s",
                    (collection, replace_source),
                )
            for row in rows:
                await conn.execute(
                    "insert into knowledge_chunks "
                    "(collection, source, title, category, content, metadata, embedding) "
                    "values (%s, %s, %s, %s, %s, %s, %s::vector)",
                    (
                        collection,
                        row["source"],
                        row.get("title"),
                        row.get("category"),
                        row["content"],
                        json.dumps(row.get("metadata") or {}),
                        _vec(row["embedding"]),
                    ),
                )
        return len(rows)

    async def has_ticket_chunks(self, source: str, ticket_id: int) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select 1 from knowledge_chunks where collection = 'past_ticket' "
                "and source = %s and metadata->>'ticket_id' = %s limit 1",
                (source, str(ticket_id)),
            )
            return await cur.fetchone() is not None

    async def upsert_product_specs(self, rows: Sequence[dict[str, Any]]) -> int:
        async with self._pool.connection() as conn, conn.transaction():
            for row in rows:
                await conn.execute(
                    "insert into product_specs "
                    "(sku, name, inner_length_in, inner_width_in, inner_depth_in, notes) "
                    "values (%(sku)s, %(name)s, %(inner_length_in)s, %(inner_width_in)s, "
                    "%(inner_depth_in)s, %(notes)s) "
                    "on conflict (sku) do update set name = excluded.name, "
                    "inner_length_in = excluded.inner_length_in, "
                    "inner_width_in = excluded.inner_width_in, "
                    "inner_depth_in = excluded.inner_depth_in, notes = excluded.notes",
                    row,
                )
        return len(rows)

    async def apply_migration(self, sql: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(sql)

    # ------------------------------------------------------------ runs and learning

    async def save_run(self, record: dict[str, Any]) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "insert into ticket_runs "
                "(id, ticket_id, dry_run, outcome, intent, plan, draft, evaluation, steps, error) "
                "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    record["id"],
                    record["ticket_id"],
                    record["dry_run"],
                    record["outcome"],
                    _json(record.get("intent")),
                    _json(record.get("plan")),
                    _json(record.get("draft")),
                    _json(record.get("evaluation")),
                    json.dumps(record.get("steps") or [], default=str),
                    record.get("error"),
                ),
            )

    async def save_draft(
        self,
        *,
        run_id: UUID,
        ticket_id: int,
        intent: str | None,
        customer_message: str,
        draft_reply: str,
        sent_by_ai: bool,
    ) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "insert into reply_drafts "
                "(run_id, ticket_id, intent, customer_message, draft_reply, sent_by_ai) "
                "values (%s, %s, %s, %s, %s, %s)",
                (run_id, ticket_id, intent, customer_message, draft_reply, sent_by_ai),
            )

    async def pending_drafts(
        self, older_than: datetime, newer_than: datetime
    ) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "select id, ticket_id, intent, customer_message, draft_reply, created_at "
                "from reply_drafts where status = 'pending' and not sent_by_ai "
                "and created_at between %s and %s order by created_at",
                (newer_than, older_than),
            )
            return list(await cur.fetchall())

    async def mark_draft(self, draft_id: int, status: str) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "update reply_drafts set status = %s, processed_at = now() where id = %s",
                (status, draft_id),
            )

    async def insert_lesson(
        self,
        *,
        draft_id: int,
        topic: str,
        situation: str,
        lesson: str,
        example_reply: str,
        embedding: list[float],
    ) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                "insert into learned_lessons "
                "(draft_id, topic, situation, lesson, example_reply, embedding) "
                "values (%s, %s, %s, %s, %s, %s::vector)",
                (draft_id, topic, situation, lesson, example_reply, _vec(embedding)),
            )


def _json(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, default=str)
