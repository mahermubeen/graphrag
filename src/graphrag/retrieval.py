"""Retrieval. All queries run inside a tenant transaction, so RLS limits them to
the caller's workspace without any WHERE clause here.

- `hybrid_search`: full-text (exact names, IDs like INC-2026-031) + vector
  similarity (meaning), fused with reciprocal rank fusion.
- `expand_graph`: entities mentioned in the top chunks, then a bounded walk
  over relations (depth <= N, node cap), returning the subgraph and the chunks
  that are evidence for its edges. Those evidence chunks are how multi-hop
  questions reach a fact that plain search never ranked."""

from __future__ import annotations

from dataclasses import dataclass, field

from graphrag.db import Conn

RRF_K = 60
CANDIDATES = 30


@dataclass(frozen=True)
class Passage:
    chunk_id: int
    document_id: str
    title: str
    content: str
    score: float
    via: str  # "search" or "graph"


@dataclass(frozen=True)
class Edge:
    source: str
    type: str
    target: str
    chunk_id: int


@dataclass
class Subgraph:
    nodes: list[dict[str, object]] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)


def hybrid_search(conn: Conn, question: str, embedding: list[float], k: int) -> list[Passage]:
    # RLS filters rows after the HNSW index scan; iterative scans keep going
    # until enough visible rows are found (pgvector >= 0.8).
    conn.execute("set local hnsw.ef_search = 100")
    conn.execute("set local hnsw.iterative_scan = relaxed_order")
    rows = conn.execute(
        """
        with fts as (
          select c.id, row_number() over (order by ts_rank_cd(c.tsv, q) desc) as r
          from chunks c, websearch_to_tsquery('english', %(q)s) q
          where c.tsv @@ q
          order by r limit %(n)s
        ),
        vec as (
          select c.id, row_number() over (order by c.embedding <=> %(e)s::vector) as r
          from chunks c
          where c.embedding is not null
          order by c.embedding <=> %(e)s::vector limit %(n)s
        ),
        fused as (
          select coalesce(fts.id, vec.id) as id,
                 coalesce(1.0 / (%(rrf)s + fts.r), 0) + coalesce(1.0 / (%(rrf)s + vec.r), 0) as score
          from fts full outer join vec on fts.id = vec.id
        )
        select c.id, c.document_id, d.title, c.content, f.score
        from fused f
        join chunks c on c.id = f.id
        join documents d on d.id = c.document_id
        where d.status = 'ready'
        order by f.score desc, c.id
        limit %(k)s
        """,
        {"q": question, "e": embedding, "n": CANDIDATES, "rrf": RRF_K, "k": k},
    ).fetchall()
    return [
        Passage(
            int(str(r["id"])),
            str(r["document_id"]),
            str(r["title"]),
            str(r["content"]),
            float(str(r["score"])),
            "search",
        )
        for r in rows
    ]


def expand_graph(
    conn: Conn,
    seed_chunk_ids: list[int],
    depth: int,
    max_nodes: int,
    max_extra_chunks: int,
    *,
    question_terms: list[str] | None = None,
    question_embedding: list[float] | None = None,
) -> tuple[Subgraph, list[Passage]]:
    """Walk from the entities in the seed chunks, plus entities the question
    names directly (any alias matching a 1-4 word n-gram of the question)."""
    if not seed_chunk_ids and not question_terms:
        return Subgraph(), []
    node_rows = conn.execute(
        """
        with recursive walk(entity_id, depth) as (
          select ce.entity_id, 0 from chunk_entities ce where ce.chunk_id = any(%(seeds)s)
          union
          select a.entity_id, 0 from entity_aliases a where a.alias_norm = any(%(terms)s)
          union
          select case when r.src_id = w.entity_id then r.dst_id else r.src_id end, w.depth + 1
          from walk w
          join relations r on r.src_id = w.entity_id or r.dst_id = w.entity_id
          where w.depth < %(depth)s
        )
        select e.id, e.name, e.type, min(w.depth) as depth
        from walk w join entities e on e.id = w.entity_id
        group by e.id, e.name, e.type
        order by depth, e.id
        limit %(max)s
        """,
        {"seeds": seed_chunk_ids, "terms": question_terms or [], "depth": depth, "max": max_nodes},
    ).fetchall()
    if not node_rows:
        return Subgraph(), []
    node_ids = [int(str(r["id"])) for r in node_rows]

    edge_rows = conn.execute(
        """
        select r.src_id, s.name as source, r.type, r.dst_id, t.name as target, r.chunk_id
        from relations r
        join entities s on s.id = r.src_id
        join entities t on t.id = r.dst_id
        where r.src_id = any(%(ids)s) and r.dst_id = any(%(ids)s)
        order by r.id
        limit 200
        """,
        {"ids": node_ids},
    ).fetchall()
    graph = Subgraph(
        nodes=[
            {
                "id": int(str(r["id"])),
                "name": str(r["name"]),
                "type": str(r["type"]),
                "depth": int(str(r["depth"])),
            }
            for r in node_rows
        ],
        edges=[
            Edge(str(r["source"]), str(r["type"]), str(r["target"]), int(str(r["chunk_id"])))
            for r in edge_rows
        ],
    )

    # Evidence chunks: those holding an edge of the subgraph, not already retrieved.
    # Rank them by (1) how many hops the edge is from the question's anchor
    # entities, (2) similarity to the question. The anchor is what the question
    # names (alias match); if it names nothing, the entities of the best search hit.
    # Found in the live evals: ranking by walk depth tied almost everything, and
    # anchoring on the top hit alone failed when search ranked the wrong incident
    # first even though the question named the right one.
    named = _entities_named(conn, question_terms or [])
    anchor = named or (_entities_of(conn, seed_chunk_ids[0]) if seed_chunk_ids else set())
    hops = _hops_from(anchor, [(int(str(r["src_id"])), int(str(r["dst_id"]))) for r in edge_rows])
    far = len(node_ids) + 1
    seen = set(seed_chunk_ids)
    candidates: dict[int, tuple[int]] = {}
    for r in edge_rows:
        cid = int(str(r["chunk_id"]))
        if cid in seen:
            continue
        src, dst = int(str(r["src_id"])), int(str(r["dst_id"]))
        key = (min(hops.get(src, far), hops.get(dst, far)),)
        candidates[cid] = min(candidates.get(cid, key), key)
    distance = _distances(conn, list(candidates), question_embedding)
    extra_ids = sorted(candidates, key=lambda c: (*candidates[c], distance.get(c, 2.0), c))[:max_extra_chunks]
    if not extra_ids:
        return graph, []
    rows = conn.execute(
        "select c.id, c.document_id, d.title, c.content from chunks c"
        " join documents d on d.id = c.document_id where c.id = any(%s)",
        (extra_ids,),
    ).fetchall()
    by_id = {int(str(r["id"])): r for r in rows}
    extra = [
        Passage(
            cid,
            str(by_id[cid]["document_id"]),
            str(by_id[cid]["title"]),
            str(by_id[cid]["content"]),
            0.0,
            "graph",
        )
        for cid in extra_ids
        if cid in by_id
    ]
    return graph, extra


def _entities_of(conn: Conn, chunk_id: int) -> set[int]:
    rows = conn.execute("select entity_id from chunk_entities where chunk_id = %s", (chunk_id,)).fetchall()
    return {int(str(r["entity_id"])) for r in rows}


def _distances(conn: Conn, chunk_ids: list[int], embedding: list[float] | None) -> dict[int, float]:
    """Cosine distance of each chunk to the question (smaller = closer)."""
    if not chunk_ids or embedding is None:
        return {}
    rows = conn.execute(
        "select id, embedding <=> %s::vector as d from chunks where id = any(%s) and embedding is not null",
        (embedding, chunk_ids),
    ).fetchall()
    return {int(str(r["id"])): float(str(r["d"])) for r in rows}


def _entities_named(conn: Conn, terms: list[str]) -> set[int]:
    if not terms:
        return set()
    rows = conn.execute(
        "select distinct entity_id from entity_aliases"
        " where alias_norm = any(%s) and source in ('name', 'llm')",
        (terms,),
    ).fetchall()
    return {int(str(r["entity_id"])) for r in rows}


def _hops_from(start: set[int], edges: list[tuple[int, int]]) -> dict[int, int]:
    """Breadth-first hop counts from `start` over undirected edges."""
    neighbours: dict[int, set[int]] = {}
    for a, b in edges:
        neighbours.setdefault(a, set()).add(b)
        neighbours.setdefault(b, set()).add(a)
    hops = dict.fromkeys(start, 0)
    frontier = list(start)
    while frontier:
        nxt = []
        for node in frontier:
            for n in neighbours.get(node, ()):
                if n not in hops:
                    hops[n] = hops[node] + 1
                    nxt.append(n)
        frontier = nxt
    return hops
