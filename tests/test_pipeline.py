"""Ingest -> retrieve -> answer on a real Postgres, with fake models."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

import fakeredis
import pytest
from psycopg_pool import ConnectionPool

from graphrag.answer import NOT_FOUND, QueryService
from graphrag.budget import Budget, BudgetExceeded
from graphrag.db import Conn, admin_tx, tenant_tx
from graphrag.documents import parse_upload
from graphrag.extraction import Entity
from graphrag.ingest import Ingestor, reclaim_stale
from graphrag.llm import InsufficientCredits, LLMError
from graphrag.resolve import question_aliases, resolve_entity
from graphrag.retrieval import expand_graph
from tests.conftest import Pool, TwoWorkspaces, one
from tests.fakes import FakeChat, FakeEmbedder

TEAMS = """# Teams

Team Atlas owns Billing Service. Team Atlas is based in the Lisbon office and holds a weekly planning meeting.

Team Harbor owns Search Service. Team Harbor maintains the search relevance dashboards."""

INCIDENTS = """# Incidents

INC-7 affected Billing Service for 47 minutes after a database failover in March."""

FILLER = """# Handbook

The cafeteria opens at eight. Parking permits are renewed every January. The library lends laptops."""


def multi_hop_answerer(user: str) -> dict[str, Any]:
    """Answers 'which team' only when it can see both the incident and the owner."""
    blocks = dict(re.findall(r'<source id="(c\d+)"[^>]*>\n(.*?)\n</source>', user, re.S))
    incident = next((k for k, v in blocks.items() if "INC-7 affected Billing Service" in v), None)
    owner = next((k for k, v in blocks.items() if "Team Atlas owns Billing Service" in v), None)
    if incident and owner:
        return {
            "answer": "Team Atlas owns the service INC-7 affected.",
            "citations": [incident, owner],
            "confidence": "high",
        }
    return {"answer": None, "citations": [], "confidence": "low"}


def make(
    pool: ConnectionPool[Conn],
    chat: FakeChat | None = None,
    budget: Budget | None = None,
    top_k: int = 1,
    cache: Any = None,
) -> tuple[Ingestor, QueryService, FakeChat, Budget]:
    chat = chat or FakeChat(multi_hop_answerer)
    emb = FakeEmbedder()
    budget = budget or Budget(pool, Decimal("1000"))
    ing = Ingestor(pool, chat, emb, budget, extract_model="x", chunk_tokens=120, chunk_overlap=10)
    qs = QueryService(
        pool,
        chat,
        emb,
        budget,
        cache,
        answer_model="a",
        embedding_model="e",
        top_k=top_k,
        graph_depth=2,
        graph_max_nodes=40,
        graph_extra_chunks=4,
    )
    return ing, qs, chat, budget


def ingest_all(ing: Ingestor, ws: UUID, docs: dict[str, str]) -> None:
    for name, text in docs.items():
        sub = ing.submit(ws, name, parse_upload(name, text.encode()))
        assert ing.process(ws, sub.id) == "ready"


def test_graphrag_answers_multi_hop_that_rag_misses(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, qs, _, _ = make(pool)
    ingest_all(ing, ws, {"teams.md": TEAMS, "incidents.md": INCIDENTS, "handbook.md": FILLER})

    q = "Which team owns the service that INC-7 affected?"
    rag = qs.ask(ws, q, "rag")
    graph = qs.ask(ws, q, "graphrag")

    assert rag.refused and rag.answer == NOT_FOUND
    assert not graph.refused and "Team Atlas" in graph.answer
    assert {c.title for c in graph.citations} == {"teams.md", "incidents.md"}
    # RAG saw one passage; GraphRAG reached the other document through the graph
    assert len(rag.retrieved) == 1
    via_graph = [p for p in graph.retrieved if p["via"] == "graph"]
    assert via_graph and {p["title"] for p in graph.retrieved} >= {"teams.md", "incidents.md"}
    assert rag.retrieved[0]["title"] not in {p["title"] for p in via_graph}
    assert {e["source"] for e in graph.graph["edges"]} >= {"INC-7", "Team Atlas"}
    assert graph.tokens > 0 and Decimal(graph.cost_usd) > 0


def test_hybrid_search_finds_exact_ids(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, qs, _, _ = make(pool, chat=FakeChat(), top_k=3)
    ingest_all(ing, ws, {"teams.md": TEAMS, "incidents.md": INCIDENTS, "handbook.md": FILLER})
    r = qs.ask(ws, "INC-7", "rag")
    assert r.retrieved[0]["title"] == "incidents.md"


def test_graph_is_stored_and_entities_merged(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, _, _, _ = make(pool)
    ingest_all(ing, ws, {"teams.md": TEAMS, "incidents.md": INCIDENTS})
    with tenant_tx(pool, ws) as conn:
        names = [r["name"] for r in conn.execute("select name from entities order by name").fetchall()]
        rels = conn.execute(
            "select s.name as s, r.type, t.name as t from relations r"
            " join entities s on s.id = r.src_id join entities t on t.id = r.dst_id order by 1, 3"
        ).fetchall()
    assert names.count("Billing Service") == 1  # merged across documents
    assert ("INC-7", "affected", "Billing Service") in {(r["s"], r["type"], r["t"]) for r in rels}


def test_submit_is_idempotent_and_process_claims_once(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, _, chat, _ = make(pool)
    first = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    again = ing.submit(ws, "copy.md", parse_upload("copy.md", TEAMS.encode()))
    assert first.created and not again.created and again.id == first.id
    assert ing.process(ws, first.id) == "ready"
    calls = len(chat.calls)
    assert ing.process(ws, first.id) == "skipped"
    assert len(chat.calls) == calls  # no second paid run


def test_llm_failure_marks_document_failed(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    chat = FakeChat()
    chat.fail = LLMError("HTTP 500: boom")
    ing, _, _, _ = make(pool, chat=chat)
    sub = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    assert ing.process(ws, sub.id) == "failed"
    with tenant_tx(pool, ws) as conn:
        row = conn.execute("select status, error from documents where id = %s", (sub.id,)).fetchone()
    row = one(row)
    assert row["status"] == "failed" and "boom" in str(row["error"])


def test_daily_quota_blocks_ingest_and_query(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    with admin_tx(pool) as conn:
        conn.execute("update workspaces set daily_token_quota = 5 where id = %s", (ws,))
    ing, qs, chat, _ = make(pool)
    sub = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    assert ing.process(ws, sub.id) == "pending"  # parked, not failed: retry tomorrow / after raising quota
    with pytest.raises(BudgetExceeded) as e:
        qs.ask(ws, "Who owns Billing Service?", "rag")
    assert not e.value.global_cap
    assert chat.calls == []  # nothing paid was called


def test_kill_switch_and_global_cap(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), (other, _) = two_workspaces
    off = Budget(pool, Decimal("1000"), ai_enabled=False)
    with pytest.raises(BudgetExceeded) as e:
        off.check(ws, 1)
    assert e.value.global_cap

    capped = Budget(pool, Decimal("0.5"))
    with tenant_tx(pool, other) as conn:  # another workspace's spend counts towards the global cap
        conn.execute(
            "insert into usage (workspace_id, kind, model, cost_usd)"
            " values (app_workspace_id(), 'answer', 'm', 999)"
        )
    with pytest.raises(BudgetExceeded, match="monthly"):
        capped.check(ws, 1)
    with admin_tx(pool) as conn:
        conn.execute("delete from usage where cost_usd = 999")


def test_answers_are_cached_until_documents_change(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    cache = fakeredis.FakeRedis()
    ing, qs, chat, _ = make(pool, cache=cache, top_k=3)
    ingest_all(ing, ws, {"teams.md": TEAMS, "incidents.md": INCIDENTS})
    q = "Which team owns the service that INC-7 affected?"
    first = qs.ask(ws, q, "graphrag")
    answers_before = chat.calls.count("answer")
    second = qs.ask(ws, q, "graphrag")
    assert not first.cached and second.cached and second.answer == first.answer
    assert chat.calls.count("answer") == answers_before
    ingest_all(ing, ws, {"handbook.md": FILLER})
    assert not qs.ask(ws, q, "graphrag").cached


def test_query_with_no_documents_refuses_without_calling_the_model(
    pool: Pool, two_workspaces: TwoWorkspaces
) -> None:
    (ws, _), _ = two_workspaces
    _, qs, chat, _ = make(pool)
    r = qs.ask(ws, "Anything?", "graphrag")
    assert r.refused and "answer" not in chat.calls


def test_rls_keeps_retrieval_inside_the_workspace(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), (b, _) = two_workspaces
    ing, qs, _, _ = make(pool, chat=FakeChat(), top_k=5)
    ingest_all(ing, b, {"incidents.md": INCIDENTS})
    r = qs.ask(a, "INC-7 affected Billing Service", "graphrag")
    assert r.retrieved == [] and r.refused


def test_retry_does_not_re_extract_chunks_without_entities(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, _, chat, _ = make(pool)
    sub = ing.submit(ws, "handbook.md", parse_upload("handbook.md", FILLER.encode()))  # no relations in it
    with tenant_tx(pool, ws) as conn:  # simulate a crash after extraction, before "ready"
        conn.execute("update documents set status = 'pending' where id = %s", (sub.id,))
    assert ing.process(ws, sub.id) == "ready"
    first = chat.calls.count("knowledge_graph")
    with tenant_tx(pool, ws) as conn:
        conn.execute("update documents set status = 'pending' where id = %s", (sub.id,))
    assert ing.process(ws, sub.id) == "ready"
    assert first > 0 and chat.calls.count("knowledge_graph") == first  # nothing paid twice


def test_interrupted_processing_is_reclaimed(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, _, _, _ = make(pool)
    sub = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    with tenant_tx(pool, ws) as conn:
        conn.execute(
            "update documents set status = 'processing', processing_started_at = now() - interval '1 hour'"
            " where id = %s",
            (sub.id,),
        )
    fresh = ing.submit(ws, "incidents.md", parse_upload("incidents.md", INCIDENTS.encode()))
    with tenant_tx(pool, ws) as conn:
        conn.execute(
            "update documents set status = 'processing', processing_started_at = now() where id = %s",
            (fresh.id,),
        )
    assert reclaim_stale(pool, older_than_minutes=15) >= 1
    with tenant_tx(pool, ws) as conn:
        rows = {
            str(r["id"]): r["status"]
            for r in conn.execute(
                "select id, status from documents where id = any(%s)", ([sub.id, fresh.id],)
            )
        }
    assert rows[str(sub.id)] == "pending"  # stale one reclaimed
    assert rows[str(fresh.id)] == "processing"  # recent one left alone
    assert ing.process(ws, sub.id) == "ready"


def test_delete_removes_document_graph_and_orphan_entities(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), (other, _) = two_workspaces
    ing, _, _, _ = make(pool)
    ingest_all(ing, ws, {"teams.md": TEAMS, "incidents.md": INCIDENTS})
    with tenant_tx(pool, ws) as conn:
        doc = one(conn.execute("select id from documents where title = 'incidents.md'").fetchone())["id"]
    assert ing.delete(other, UUID(str(doc))) == "not_found"  # other workspace can't delete it
    assert ing.delete(ws, UUID(str(doc))) == "deleted"
    with tenant_tx(pool, ws) as conn:
        names = {r["name"] for r in conn.execute("select name from entities").fetchall()}
        n_chunks = one(
            conn.execute("select count(*) as n from chunks where document_id = %s", (doc,)).fetchone()
        )
    assert "INC-7" not in names  # only mentioned by the deleted document
    assert "Billing Service" in names  # still mentioned by teams.md
    assert n_chunks["n"] == 0
    assert ing.delete(ws, UUID(str(doc))) == "not_found"


def test_delete_refuses_while_processing(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    ing, _, _, _ = make(pool)
    sub = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    with tenant_tx(pool, ws) as conn:
        conn.execute("update documents set status = 'processing' where id = %s", (sub.id,))
    assert ing.delete(ws, sub.id) == "busy"


def test_timestamps_are_utc(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    with tenant_tx(pool, ws) as conn:
        tz = one(conn.execute("show timezone").fetchone())
    assert tz["TimeZone"] == "UTC"


def test_graph_evidence_is_ranked_by_relevance_not_chunk_id(
    pool: Pool, two_workspaces: TwoWorkspaces
) -> None:
    """Regression from the first live eval: with more candidate evidence chunks
    than slots, lower-numbered but irrelevant chunks used to win."""
    (ws, _), _ = two_workspaces
    ing, qs, _, _ = make(pool, top_k=1)
    noise = "\n\n".join(
        f"## Dependency {i}\n\nBilling Service depends on Ledger{i} DB. Ledger{i} DB runs on Cluster{i}."
        for i in range(6)
    )
    ingest_all(ing, ws, {"deps.md": f"# Dependencies\n\n{noise}"})  # ingested first: lowest chunk ids
    ingest_all(ing, ws, {"incidents.md": INCIDENTS, "teams.md": TEAMS})
    # The question doesn't name the incident, so the owner can only be reached
    # through the graph: incident chunk -> Billing Service -> "Team Atlas owns ...".
    q = "What team owns the service affected for 47 minutes after a database failover in March?"
    r = qs.ask(ws, q, "graphrag")
    assert r.retrieved[0]["title"] == "incidents.md"  # search found the incident
    assert any(p["title"] == "teams.md" and p["via"] == "graph" for p in r.retrieved), r.retrieved
    assert not r.refused and "Team Atlas" in r.answer


def test_entities_named_in_the_question_anchor_the_evidence(
    pool: Pool, two_workspaces: TwoWorkspaces
) -> None:
    """Regression from the second live eval: search ranked the wrong incident
    first, so evidence near *its* service won. The question names INC-8; evidence
    must follow INC-8 -> Search Service -> Team Harbor."""
    (ws, _), _ = two_workspaces
    ing, _, _, _ = make(pool)
    two_incidents = (
        "# Incidents\n\n## INC-7\n\nINC-7 affected Billing Service.\n\n"
        "## INC-8\n\nINC-8 affected Search Service."
    )
    teams = (
        "# Teams\n\n## Atlas\n\nTeam Atlas owns Billing Service.\n\n"
        "## Harbor\n\nTeam Harbor owns Search Service."
    )
    ingest_all(ing, ws, {"incidents.md": two_incidents, "teams.md": teams})
    with tenant_tx(pool, ws) as conn:
        by_text = {
            str(r["content"]): int(str(r["id"])) for r in conn.execute("select id, content from chunks")
        }
        inc7 = next(cid for text, cid in by_text.items() if "INC-7 affected" in text)
        inc8 = next(cid for text, cid in by_text.items() if "INC-8 affected" in text)
        _, extra = expand_graph(
            conn,
            [inc7, inc8],
            2,
            40,
            1,
            question_terms=question_aliases("Who owns the service INC-8 affected?"),
        )
    assert len(extra) == 1 and "Team Harbor owns Search Service" in extra[0].content


def test_plural_entity_types_still_merge(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    """Regression from the second live eval: the model typed "Harbor" as "teams"."""
    (ws, _), _ = two_workspaces
    with tenant_tx(pool, ws) as conn:
        team = resolve_entity(conn, Entity(name="Team Harbor", type="team"))
        assert resolve_entity(conn, Entity(name="Harbor", type="Teams")) == team


def test_uploading_a_failed_document_again_retries_it(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    """Found in the live run: after the provider ran out of credit the document was
    'failed', and re-uploading only returned the failed duplicate."""
    (ws, _), _ = two_workspaces
    chat = FakeChat()
    chat.fail = InsufficientCredits("OpenRouter credit limit reached")
    ing, _, _, _ = make(pool, chat=chat)
    first = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    assert ing.process(ws, first.id) == "failed"
    chat.fail = None  # credit topped up
    again = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    assert again.id == first.id and again.created and again.status == "pending"
    assert ing.process(ws, again.id) == "ready"
    ready = ing.submit(ws, "teams.md", parse_upload("teams.md", TEAMS.encode()))
    assert not ready.created and ready.status == "ready"  # a ready duplicate is still just a duplicate
