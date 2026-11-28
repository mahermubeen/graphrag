# Architecture

## Overview
A FastAPI service with an ingest worker, Postgres (pgvector) as the only database, Redis for rate limits and caches, and OpenRouter for models. Every request is authenticated by an API key that maps to one workspace; all its queries run under row level security for that workspace.

```mermaid
flowchart LR
  client[UI / API client] -->|own API only| api[FastAPI: auth, validation, rate limits, budget caps]
  api --> pg[(Postgres + pgvector, RLS on)]
  api --> redis[(Redis: rate limits, caches)]
  api --> or[OpenRouter: chat + embeddings]
  worker[Worker] --> pg
  worker --> or
```

## Numbers
| | Value |
|---|---|
| Expected load | Portfolio scale: a few workspaces, hundreds of documents, ~1 query/s peak |
| Data | ~350-token chunks; 1536-dim vectors (~6 KB each); a 100-page handbook ≈ 150 chunks ≈ 1 MB of vectors |
| Ingest cost | 1 embedding call per document (batched by 64) + 1 extraction call per chunk |
| Query cost | 1 embedding (cached in Redis) + 1 answer call; GraphRAG adds up to 4 evidence chunks to the prompt |
| Latency target | p95 < 5 s per query, dominated by the answer model; retrieval is a few ms |
| Monthly cost ceiling | `GRAPHRAG_MONTHLY_BUDGET_USD` (default $5), plus the OpenRouter key limit |

## Components
| Part | Responsibility | Code |
|---|---|---|
| API | Routes, auth, rate limits, error mapping, UI | `src/graphrag/api.py` |
| Ingest | Submit (chunk, store), process (embed, extract graph), atomic claim | `src/graphrag/ingest.py` |
| Retrieval | Hybrid search with RRF, subgraph walk, evidence chunks | `src/graphrag/retrieval.py` |
| Answering | Context building, structured answer, citation validation, caching | `src/graphrag/answer.py` |
| Extraction | Prompt, schema, validation of entities and relations | `src/graphrag/extraction.py` |
| Model client | OpenRouter chat (JSON schema) and embeddings, retries, usage | `src/graphrag/llm.py` |
| Budget | Kill switch, monthly cap, daily quota, usage records | `src/graphrag/budget.py` |
| Data access | Pool, `tenant_tx` (RLS), `system_tx` (owner) | `src/graphrag/db.py` |

## Data flow: a GraphRAG query
1. `Authorization: Bearer grk_…` → SHA-256 → `auth_resolve_key()` (SECURITY DEFINER, one row; revoked/expired keys don't match) → workspace ID + scopes; the route checks its scope (`query`).
2. Rate limit `query:<workspace>` in Redis (fail-closed). Budget check (kill switch, month spend, today's tokens).
3. Answer cache lookup: key = workspace + document-set version + mode + model + question hash.
4. Embed the question (Redis-cached by question hash).
5. In one `tenant_tx`: full-text top 30 + vector top 30 → RRF → top k ready chunks; entities in those chunks; recursive walk over relations (depth ≤ 2, ≤ 40 nodes); evidence chunks of the subgraph's edges, closest first, up to 4.
6. Prompt: delimited `<source id="cN">` blocks + graph facts from visible sources only; strict JSON schema answer.
7. Validate: pydantic shape, citations ⊆ sent IDs, else refusal. Record usage (tokens, cost) in the same tenant.

## Ingest lifecycle
`pending` → (atomic claim, `processing_started_at` set) `processing` → `ready` or `failed`. Budget stops park the document back at `pending`. The worker returns documents stuck in `processing` for more than 15 minutes to `pending`. Each chunk gets `extracted_at` once extracted, so a retry never pays twice for the same chunk. Documents being processed can't be deleted (409). Uploading the same content as a `failed` document puts it back to `pending` (the retry path, e.g. after the provider's credit is topped up); already embedded chunks aren't paid for again.

## Entity resolution
At ingest, each extracted entity resolves in order: its name or a validated model-suggested alias already names an entity → reuse it; its core name (without generic words like "team", "service") matches an entity of a compatible type → reuse it; otherwise create it. Aliases are stored in `entity_aliases` with their source (`name`, `llm`, `core`). At query time, entities whose aliases appear in the question also seed the graph walk. `graphrag merge-entities` applies the same rules to existing data. See ADR 0005.

## Data model and access control
`workspaces` ← `api_keys`, `documents` ← `chunks` (tsvector GIN, vector HNSW) ← `chunk_entities` → `entities` ← `relations` (src, dst, type, evidence chunk), `entity_aliases`, `usage`. Every table has `workspace_id` (or is `workspaces`), RLS enabled, and policy `workspace_id = app_workspace_id()` with `WITH CHECK`. Requests run as `graphrag_app` (no `BYPASSRLS`, not owner); in production the connection itself is a login that is only a member of `graphrag_app`, and `api_keys.key_hash` isn't readable by it. See ADRs 0002 and 0004.

## Caching
| Cache | Key | TTL | Invalidation | If Redis is down |
|---|---|---|---|---|
| Question embedding | model + question hash | 1 day | none needed (deterministic) | compute it |
| Answer | workspace + doc-set version + mode + model + question hash | 10 min | doc-set version changes when a document becomes ready | answer normally |

## Rate limiting and quotas
- `api:<workspace>`: 4 × the query limit per minute on every authenticated route, fail-open.
- `query:<workspace>`: `GRAPHRAG_RATE_LIMIT_PER_MINUTE` (default 30), fail-closed (503) because it's the paid route.
- Sliding-window counter in one Lua script with Redis time (same as `redis-rate-limiter`).
- Daily token quota per workspace in `workspaces.daily_token_quota`, checked against `usage` before each paid call.

## Cost and budget caps
| Layer | Where | Effect |
|---|---|---|
| Kill switch | `GRAPHRAG_AI_ENABLED=false` | All paid calls refused (503) |
| Global monthly cap | `GRAPHRAG_MONTHLY_BUDGET_USD` vs `sum(usage.cost_usd)` this month | 503 for everyone until next month or raised |
| Workspace daily quota | `workspaces.daily_token_quota` | 429 for that workspace; ingest parks documents as pending |
| Provider | OpenRouter key credit limit | 402 → 503, not retried |

## Scaling and bottlenecks
First bottleneck: ingest, because extraction is one LLM call per chunk, sequential per document. Next steps: run several workers (the atomic claim already makes that safe), batch several chunks per extraction call, use a cheaper extraction model. Query side: the answer model dominates latency; retrieval stays in single-digit ms until hundreds of thousands of chunks per workspace, then partition chunks by workspace and tune HNSW.

## Decisions and trade-offs
| Decision | Why | Alternative rejected |
|---|---|---|
| Postgres for everything | One store, one security model | Neo4j + vector DB |
| RLS + SET LOCAL ROLE | Defence in depth for tenant isolation | WHERE clauses only |
| Code-validated citations | No invented sources | Trusting the model's citations |
| Sync FastAPI routes + psycopg pool | Simple, blocking calls run in the threadpool | async everywhere |
