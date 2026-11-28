"""Ingestion: upload -> chunks -> embeddings -> entities and relations.

`submit` stores the document and its chunks (chunking is cheap and needs no
AI) as `pending`; it is idempotent per content hash. `process` claims the
document atomically (pending -> processing) so a background task and the
worker can't both run it, checks the budget before every paid call, and writes
everything inside RLS-scoped transactions."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from uuid import UUID

from psycopg_pool import ConnectionPool

from graphrag.budget import Budget, BudgetExceeded
from graphrag.chunking import chunk_text
from graphrag.db import Conn, system_tx, tenant_tx
from graphrag.documents import ParsedFile
from graphrag.extraction import Extraction, extract
from graphrag.llm import ChatModel, Embedder, LLMError
from graphrag.normalize import norm_name

log = logging.getLogger(__name__)

# rough output allowance per extraction call, for the pre-call budget check
EXTRACT_OUTPUT_TOKENS = 800


@dataclass(frozen=True)
class Submitted:
    id: UUID
    status: str
    created: bool


class Ingestor:
    def __init__(
        self,
        pool: ConnectionPool[Conn],
        chat: ChatModel,
        embedder: Embedder,
        budget: Budget,
        *,
        extract_model: str,
        chunk_tokens: int = 350,
        chunk_overlap: int = 50,
    ) -> None:
        self._pool = pool
        self._chat = chat
        self._embedder = embedder
        self._budget = budget
        self._extract_model = extract_model
        self._chunk_tokens = chunk_tokens
        self._chunk_overlap = chunk_overlap

    # ---------------------------------------------------------------- submit
    def submit(self, workspace_id: UUID, title: str, parsed: ParsedFile) -> Submitted:
        digest = hashlib.sha256(parsed.text.encode()).digest()
        chunks = chunk_text(parsed.text, self._chunk_tokens, self._chunk_overlap)
        if not chunks:
            raise ValueError("document has no text")
        with tenant_tx(self._pool, workspace_id) as conn:
            row = conn.execute(
                "insert into documents (workspace_id, title, content_hash, mime)"
                " values (app_workspace_id(), %s, %s, %s)"
                " on conflict (workspace_id, content_hash) do nothing returning id, status",
                (title, digest, parsed.mime),
            ).fetchone()
            if row is None:
                existing = conn.execute(
                    "select id, status from documents where content_hash = %s", (digest,)
                ).fetchone()
                if existing is None:
                    raise RuntimeError("document conflict but no existing row visible")
                return Submitted(UUID(str(existing["id"])), str(existing["status"]), False)
            doc_id = UUID(str(row["id"]))
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into chunks (workspace_id, document_id, ord, content, token_count)"
                    " values (app_workspace_id(), %s, %s, %s, %s)",
                    [(doc_id, c.ord, c.text, c.token_count) for c in chunks],
                )
        return Submitted(doc_id, "pending", True)

    # --------------------------------------------------------------- process
    def process(self, workspace_id: UUID, document_id: UUID) -> str:
        """Embed and extract a pending document. Returns the final status."""
        with tenant_tx(self._pool, workspace_id) as conn:
            claimed = conn.execute(
                "update documents set status = 'processing', error = null, processing_started_at = now()"
                " where id = %s and status = 'pending' returning title",
                (document_id,),
            ).fetchone()
        if claimed is None:
            return "skipped"  # already processed, being processed, or not ours
        title = str(claimed["title"])
        try:
            self._embed_chunks(workspace_id, document_id)
            self._extract_graph(workspace_id, document_id, title)
        except BudgetExceeded as e:
            return self._fail(workspace_id, document_id, f"budget: {e.reason}", back_to_pending=True)
        except LLMError as e:
            log.warning("ingest failed", extra={"document_id": str(document_id), "error": str(e)})
            return self._fail(workspace_id, document_id, f"AI provider error: {e}")
        with tenant_tx(self._pool, workspace_id) as conn:
            conn.execute(
                "update documents set status = 'ready', processing_started_at = null where id = %s",
                (document_id,),
            )
        return "ready"

    def process_pending(self, workspace_id: UUID, limit: int = 20) -> list[tuple[UUID, str]]:
        with tenant_tx(self._pool, workspace_id) as conn:
            rows = conn.execute(
                "select id from documents where status = 'pending' order by created_at limit %s", (limit,)
            ).fetchall()
        return [(UUID(str(r["id"])), self.process(workspace_id, UUID(str(r["id"])))) for r in rows]

    def delete(self, workspace_id: UUID, document_id: UUID) -> str:
        """Delete a document with its chunks, relations and now-orphaned entities.
        Returns "deleted", "not_found" (none in this workspace) or "busy" (being
        processed: deleting now would race the writer)."""
        with tenant_tx(self._pool, workspace_id) as conn:
            row = conn.execute(
                "select status from documents where id = %s for update", (document_id,)
            ).fetchone()
            if row is None:
                return "not_found"
            if row["status"] == "processing":
                return "busy"
            conn.execute("delete from documents where id = %s", (document_id,))
            # chunks, chunk_entities and relations cascade; entities are shared
            # across documents, so remove only those no chunk mentions any more
            conn.execute(
                "delete from entities e"
                " where not exists (select 1 from chunk_entities ce where ce.entity_id = e.id)"
            )
        return "deleted"

    def _fail(
        self, workspace_id: UUID, document_id: UUID, error: str, *, back_to_pending: bool = False
    ) -> str:
        status = "pending" if back_to_pending else "failed"
        with tenant_tx(self._pool, workspace_id) as conn:
            conn.execute(
                "update documents set status = %s, error = %s, processing_started_at = null where id = %s",
                (status, error[:1000], document_id),
            )
        return status

    def _embed_chunks(self, workspace_id: UUID, document_id: UUID) -> None:
        with tenant_tx(self._pool, workspace_id) as conn:
            rows = conn.execute(
                "select id, content, token_count from chunks"
                " where document_id = %s and embedding is null order by ord",
                (document_id,),
            ).fetchall()
        if not rows:
            return
        self._budget.check(workspace_id, sum(int(str(r["token_count"])) for r in rows))
        vectors, usage = self._embedder.embed([str(r["content"]) for r in rows])
        with tenant_tx(self._pool, workspace_id) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "update chunks set embedding = %s where id = %s",
                    [(v, r["id"]) for v, r in zip(vectors, rows, strict=True)],
                )
            self._budget.record(conn, "embed", usage)

    def _extract_graph(self, workspace_id: UUID, document_id: UUID, title: str) -> None:
        with tenant_tx(self._pool, workspace_id) as conn:
            rows = conn.execute(
                "select c.id, c.content, c.token_count from chunks c"
                " where c.document_id = %s"
                " and c.extracted_at is null"
                " order by c.ord",
                (document_id,),
            ).fetchall()
        for r in rows:
            self._budget.check(workspace_id, int(str(r["token_count"])) + EXTRACT_OUTPUT_TOKENS)
            result, usage = extract(self._chat, self._extract_model, title, str(r["content"]))
            with tenant_tx(self._pool, workspace_id) as conn:
                self._store_graph(conn, int(str(r["id"])), result)
                conn.execute("update chunks set extracted_at = now() where id = %s", (r["id"],))
                self._budget.record(conn, "extract", usage)

    @staticmethod
    def _store_graph(conn: Conn, chunk_id: int, result: Extraction) -> None:
        ids: dict[str, int] = {}
        for e in result.entities:
            key = norm_name(e.name)
            row = conn.execute(
                "insert into entities (workspace_id, name, norm_name, type, description)"
                " values (app_workspace_id(), %s, %s, %s, %s)"
                " on conflict (workspace_id, norm_name) do update"
                "   set description = case when entities.description = '' then excluded.description"
                "                          else entities.description end"
                " returning id",
                (e.name, key, e.type, e.description),
            ).fetchone()
            if row is None:
                raise RuntimeError("entity upsert returned no row")
            ids[key] = int(str(row["id"]))
            conn.execute(
                "insert into chunk_entities (chunk_id, entity_id, workspace_id)"
                " values (%s, %s, app_workspace_id()) on conflict do nothing",
                (chunk_id, ids[key]),
            )
        for rel in result.relations:
            conn.execute(
                "insert into relations (workspace_id, src_id, dst_id, type, chunk_id)"
                " values (app_workspace_id(), %s, %s, %s, %s) on conflict do nothing",
                (ids[norm_name(rel.source)], ids[norm_name(rel.target)], rel.type, chunk_id),
            )


def reclaim_stale(pool: ConnectionPool[Conn], older_than_minutes: int = 15) -> int:
    """Put documents whose processing crashed back to pending, across all
    workspaces (owner role on purpose; processing itself then runs under RLS)."""
    with system_tx(pool) as conn:
        cur = conn.execute(
            "update documents set status = 'pending', processing_started_at = null,"
            " error = 'processing was interrupted; retrying'"
            " where status = 'processing'"
            " and processing_started_at < now() - make_interval(mins => %s)",
            (older_than_minutes,),
        )
    return cur.rowcount
