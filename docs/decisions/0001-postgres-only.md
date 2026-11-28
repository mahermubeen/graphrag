# 0001: Postgres for search, vectors and the graph

- Status: accepted
- Date: 2026-11-28

## Context
GraphRAG needs keyword search (exact names and IDs like `INC-2026-031`), vector search, and a graph of entities and relations, all filtered per tenant.

## Decision
One Postgres database: `tsvector` + GIN for full-text, pgvector HNSW for embeddings, `entities` / `relations` / `chunk_entities` tables walked with a recursive CTE (depth ≤ 2, node cap). Row level security covers all of it.

## Alternatives considered
- Neo4j for the graph: Cypher is nicer for deep traversals, but it's a second database to run, back up and secure, and tenant isolation would be enforced in application code only. Our traversals are 1–2 hops.
- Meilisearch / OpenSearch for search: better ranking at scale; Postgres FTS is enough at this size and keeps search under the same RLS.
- A vector database (Qdrant, Pinecone): same argument; pgvector 0.8 with iterative index scans handles filtered search.

## Consequences
- One connection pool, one backup, one security model, transactional ingest (chunks, entities and relations commit together).
- Deep or weighted graph algorithms (PageRank, community detection as in Microsoft GraphRAG) would need a graph engine or offline jobs.
- If a workspace reaches millions of chunks, revisit search (partitioning by workspace, or a dedicated engine).
