# graphrag

Ask questions across a team's documents and get answers that cite their sources, including questions whose answer is spread across several documents. Plain RAG retrieves the passages that look most like the question and misses the passage two hops away; this project also builds a knowledge graph from the documents and follows it to that passage, so an answer like *incident → affected service → owning team* comes back, and the eval harness measures how often each approach gets it right.

> **Eval results:** see [EVALS.md](EVALS.md). The table is filled from a real run (`python -m evals.run`) with the model IDs, date and cost.

## Why
Company knowledge lives in many documents: team pages, service catalogues, incident logs, project plans. The questions people ask cross them: *"Who leads the team that owns the service hit by INC-2026-044?"* Keyword or vector search finds the incident and stops. GraphRAG extracts entities and relations at ingest (`INC-2026-044 -affected-> Search Service`, `Team Harbor -owns-> Search Service`, `Tomas Ekberg -leads-> Team Harbor`) and walks them at query time to collect the evidence.

## Features
- **Hybrid retrieval:** Postgres full-text (exact names and IDs) + pgvector similarity (meaning), fused with reciprocal rank fusion.
- **Knowledge graph in Postgres:** entities and relations extracted per chunk by an LLM (strict JSON schema, validated with pydantic), merged by normalised name; bounded subgraph walk with a recursive CTE (depth ≤ 2, node cap) that adds the evidence chunks for its edges.
- **Answers with checked citations:** the model sees delimited sources only; every cited ID must be one we sent; no valid citation → "I couldn't find that in your documents."
- **RAG vs GraphRAG switch** on every query, and an **eval harness** that compares them on single-hop, multi-hop, should-refuse, prompt-injection and malformed sets, with retrieval recall, latency and cost.
- **Multi-tenant with row level security:** every table is scoped to a workspace in the database itself; requests run as a restricted role.
- **Hard budget caps:** kill switch, global monthly spend cap, per-workspace daily token quota (checked before every paid call), plus the OpenRouter key's own credit limit.
- **Abuse limits:** API keys (hashed, revocable), Redis sliding-window rate limits per workspace (fail-closed on the paid query route), upload size and type checks by content, question length limit.
- **Ops:** idempotent ingest per content hash, atomic job claim, a worker that also reclaims documents whose processing was interrupted, document deletion (chunks, relations and orphaned entities removed; cached answers invalidated), answer and embedding caches in Redis, `/healthz` and `/readyz`, RFC 9457 errors, a small UI.

## Architecture
```mermaid
flowchart LR
  ui[Browser UI / API client] -->|Bearer key| api[FastAPI]
  api -->|rate limit| redis[(Redis)]
  api -->|tenant_tx: RLS| pg[(Postgres: documents, chunks + tsvector + vector, entities, relations, usage)]
  api -->|budget check| pg
  api -->|server-side key| or[OpenRouter: extraction, answers, embeddings]
  worker[Ingest worker] --> pg
  worker --> or
```
Query path: embed question → hybrid search (top k) → *(GraphRAG)* entities in those chunks → walk relations → add evidence chunks → answer with JSON schema → validate citations → record usage. Details: [ARCHITECTURE.md](ARCHITECTURE.md).

## Decisions and trade-offs
| Decision | Why | ADR |
|---|---|---|
| Postgres for search, vectors and graph | One database, one security model, transactional ingest; traversals are 1–2 hops | [0001](docs/decisions/0001-postgres-only.md) |
| RLS + `SET LOCAL ROLE` per request | A forgotten `WHERE` can't leak another tenant's documents into a prompt | [0002](docs/decisions/0002-rls-with-set-role.md) |
| Citations validated in code | Invented sources never reach users; refusals are measurable | [0003](docs/decisions/0003-citations-checked-in-code.md) |
| Rate limiter reuses the Lua script from [redis-rate-limiter](https://github.com/mahermubeen/redis-rate-limiter) | Atomic and correct across instances | — |
| Entities merged by normalised name only | Simple and predictable; misses aliases ("Atlas" vs "Team Atlas") | see Limitations |

## Run locally
Needs Postgres 16+ with pgvector, Redis, [uv](https://docs.astral.sh/uv/), and an OpenRouter key with a credit limit set.
```bash
cp .env.example .env                  # set GRAPHRAG_OPENROUTER_API_KEY and the database URL
uv sync
uv run graphrag migrate
uv run graphrag create-workspace demo # prints the API key once
uv run graphrag serve                 # http://127.0.0.1:8000 (UI) and /docs (OpenAPI)
uv run graphrag worker                # optional: retries pending documents

# or with Docker
docker compose up --build -d   # migrates, then starts the API and worker
```
```bash
curl -H "Authorization: Bearer $KEY" -F file=@evals/corpus/teams.md http://127.0.0.1:8000/v1/documents
curl -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
     -d '{"question":"Which team owns the service affected by INC-2026-031?","mode":"graphrag"}' \
     http://127.0.0.1:8000/v1/query
```
Tests and evals:
```bash
TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres uv run pytest   # 95 tests, fake models
uv run python -m evals.run --fake    # check the harness without API calls
uv run python -m evals.run           # real run: a few cents, capped by the budget settings
scripts/check.sh --full              # ruff, mypy --strict, tests, bandit, pip-audit, hadolint, RLS check, gitleaks
```

## Quality
- **Tests (95):** chunker properties (Hypothesis), file checks by content, extraction filtering, citation validation and context escaping, OpenRouter client (retries, `Retry-After`, 402, timeouts, bad JSON, embedding dimensions), rate limiter, **RLS isolation** (reads, writes, moves, updates, deletes, DDL across tenants), the full pipeline on real Postgres including the multi-hop case RAG misses, budget caps, caching, and the HTTP API (auth, limits, error shapes, pagination, no internal errors leaked).
- **Evals:** [EVALS.md](EVALS.md). **Security:** [SECURITY.md](SECURITY.md).

## Limitations
- Extraction costs one LLM call per chunk at ingest; large corpora need batching or a cheaper extraction model.
- Entity resolution is by normalised name; aliases and abbreviations create separate nodes.
- The graph walk is unweighted and capped; no community summaries (global "what are the main themes?" questions aren't a strength).
- English full-text configuration only.

## License
MIT
