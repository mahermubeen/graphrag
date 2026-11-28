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
from graphrag.db import Conn, tenant_tx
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
                "update documents set status = 'processing', error = null"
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
            conn.execute("update documents set status = 'ready' where id = %s", (document_id,))
        return "ready"

    def process_pending(self, workspace_id: UUID, limit: int = 20) -> list[tuple[UUID, str]]:
        with tenant_tx(self._pool, workspace_id) as conn:
            rows = conn.execute(
                "select id from documents where status = 'pending' order by created_at limit %s", (limit,)
            ).fetchall()
        return [(UUID(str(r["id"])), self.process(workspace_id, UUID(str(r["id"])))) for r in rows]

    def _fail(
        self, workspace_id: UUID, document_id: UUID, error: str, *, back_to_pending: bool = False
    ) -> str:
        status = "pending" if back_to_pending else "failed"
        with tenant_tx(self._pool, workspace_id) as conn:
            conn.execute(
                "update documents set status = %s, error = %s where id = %s",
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
                " and not exists (select 1 from chunk_entities ce where ce.chunk_id = c.id)"
                " order by c.ord",
                (document_id,),
            ).fetchall()
        for r in rows:
            self._budget.check(workspace_id, int(str(r["token_count"])) + EXTRACT_OUTPUT_TOKENS)
            result, usage = extract(self._chat, self._extract_model, title, str(r["content"]))
            with tenant_tx(self._pool, workspace_id) as conn:
                self._store_graph(conn, int(str(r["id"])), result)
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
