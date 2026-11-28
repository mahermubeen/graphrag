# System design

AI can write the code for a cache or a queue in a minute. Deciding **whether** you need one, where it goes, and what happens when it fails is the engineering. Every non-trivial design choice ends up in `ARCHITECTURE.md` and, if it is hard to reverse, in an ADR (`docs/decisions/`).

## 0. Start with numbers
Before designing, write down:
- **Load:** users, requests/sec at average and peak (peak ≈ 2–10× average), read/write ratio.
- **Data:** rows or bytes per day, total after a year, largest single item.
- **Latency target:** p95 for the main user action (e.g. < 300 ms API, < 2.5 s page load, < 5 s first AI token).
- **Availability and consistency:** what breaks for users if this is down for 5 minutes, or shows data 10 seconds old?
- **Cost ceiling** per month, including paid APIs.

Rough rules: one Postgres instance handles thousands of simple queries/sec; one Redis tens of thousands of ops/sec; one app instance hundreds to thousands of req/sec. Most projects never need more than one of each plus a CDN. Don't add infrastructure for load you don't have, but know what you'd change first when it comes.

---

## Part 1: the basics every app needs

### Stateless app servers
- [ ] No session, upload or cache state kept only in process memory if you will ever run more than one instance. Sessions in a signed cookie, Redis or the DB; files in object storage.
- [ ] Any instance can serve any request, so you can scale out and restart freely.

### Caching
Cache data that is **expensive to compute, read often, and OK to be slightly stale**.

| Pattern | How | Use when |
|---|---|---|
| Cache-aside (lazy) | Read cache → on miss read DB, write cache with TTL | Default for read-heavy data |
| Write-through | Write DB and cache together | Reads must see fresh writes right away |
| Write-behind | Write cache, flush to DB later | Rarely; risks data loss |
| HTTP caching | `Cache-Control`, `ETag` / `If-None-Match`, CDN | Public, same-for-everyone responses and static assets |
| Memoisation | In-process LRU with a size cap | Pure, per-instance computations |

Checklist for every cache:
- [ ] **Key** includes everything the value depends on (tenant/user, params, version). Never cache private data under a shared key.
- [ ] **TTL** set, plus explicit **invalidation** on write (delete the key after the DB commit) or a version number in the key.
- [ ] **Stampede protection:** when a hot key expires, only one request rebuilds it (lock / single-flight); add random jitter to TTLs so keys don't expire together.
- [ ] **Bounded size** with an eviction policy (`maxmemory-policy allkeys-lru` in Redis).
- [ ] **Cache down ≠ app down:** a cache error falls back to the source, with a timeout.
- [ ] Measured: hit rate and latency before/after. A cache with a 5% hit rate is just extra complexity.

### Rate limiting
Every public endpoint has a limit; login, signup, password reset, OTP, search, uploads, AI calls and webhooks have strict ones.

| Algorithm | Behaviour | Trade-off |
|---|---|---|
| Fixed window | Count per minute bucket | Simple; allows 2× burst at the window edge |
| Sliding window log | Store every timestamp | Exact; memory grows with the limit |
| Sliding window counter | Current count + previous window × overlap weight | Near-exact, O(1) memory; good default |
| Token bucket | Tokens refill at a rate, burst up to capacity | Allows controlled bursts; good for APIs |
| Leaky bucket / queue | Process at a fixed rate | Smooths load; adds latency |

- [ ] **Key by identity:** user ID / API key for authenticated routes, IP (or IP + route) for anonymous ones; both on login (per account and per IP).
- [ ] **Client IP:** only trust `X-Forwarded-For` / `Forwarded` when the request came from your own proxy or load balancer; otherwise anyone can spoof their IP.
- [ ] **Distributed:** with more than one instance, an in-memory counter lets N instances allow N× the limit. Keep the counter in Redis and make check-and-increment **atomic** (a Lua script or a single `INCR` + `EXPIRE` with care), using Redis `TIME` rather than each server's clock.
- [ ] **Response:** `429 Too Many Requests`, `Retry-After`, and `RateLimit-Limit` / `RateLimit-Remaining` / `RateLimit-Reset` headers.
- [ ] **Limiter failure policy decided per route:** fail-open (allow if Redis is down; general traffic) or fail-closed (deny; login, payments, expensive AI).
- [ ] Also limit at the edge (CDN/WAF/API gateway/Nginx) for floods, and in the app for business rules.
- [ ] **Frontend throttling** (debounce search input, disable the button while pending, client-side cooldowns) is for UX and cost, **not security**. The server enforces the limit.

### Background work and queues
- [ ] Anything slow or retry-prone (email, PDFs, video, AI batch jobs, webhooks out, imports) runs in a job queue, not in the request. The request returns `202 Accepted` + a job ID or status URL.
- [ ] Jobs are **idempotent** (safe to run twice), have a retry limit with backoff, and land in a **dead-letter queue** when they keep failing.
- [ ] Options: Postgres-backed queue (`SKIP LOCKED`, pg-boss, Graphile Worker, Oban, River) until you need more; Redis (BullMQ, Sidekiq, RQ, Celery); SQS / Cloud Tasks; Kafka for event streams.

### Timeouts, retries and circuit breakers
- [ ] Every network call has a timeout (connect + total) shorter than the caller's timeout.
- [ ] Retries only for idempotent operations and transient errors (timeouts, 429, 502/503/504), with **exponential backoff + jitter** and a cap. Honour `Retry-After`.
- [ ] A **circuit breaker** stops calling a dependency that keeps failing, returns a fallback, and probes it again after a cool-down.
- [ ] **Bulkheads:** a slow dependency can't use up all workers/connections (separate pools, concurrency limits).

---

## Part 2: advanced system design

### Load balancing
- **L4** (TCP) is fast and protocol-agnostic; **L7** (HTTP) can route by path/host, terminate TLS, and retry.
- Algorithms: round robin, least connections, consistent hashing (when a backend should keep the same keys).
- [ ] Health checks remove dead instances; readiness checks keep starting ones out until they're warm.
- [ ] Avoid sticky sessions (they break even load and failover); make servers stateless instead.
- [ ] Graceful shutdown: stop accepting, drain in-flight requests, then exit.

### Replication and read replicas
- Primary takes writes; replicas serve reads. Replication is usually **asynchronous**, so a replica can be behind.
- [ ] Read-your-own-writes: after a user writes, read from the primary for that user for a short time (or route by session).
- [ ] Failover is tested; the app reconnects to the new primary.

### Partitioning and sharding
- **Partitioning** splits one table inside one database (Postgres declarative partitioning by time or tenant): faster pruning, cheap deletion of old data.
- **Sharding** splits data across databases. It is a last resort: cross-shard joins and transactions become hard.
- [ ] Shard key chosen so data and traffic spread evenly and most queries hit one shard (often `tenant_id`). Watch for **hot keys** (one huge customer, one viral post).
- [ ] **Consistent hashing** (with virtual nodes) so adding a node moves only ~1/N of keys.
- [ ] Redis Cluster: keys used together in one script or transaction share a **hash tag** (`rate:{user42}:a`, `rate:{user42}:b`).
- Before sharding: indexes, query fixes, caching, read replicas, partitioning, bigger machine. In that order.

### Consistency, CAP and idempotency
- **CAP:** during a network partition you choose consistency (refuse) or availability (serve possibly stale data). Decide per feature: balances and stock → consistent; feeds and counters → available.
- Consistency models: strong, read-your-writes, monotonic reads, eventual. Say which one each feature gets.
- **Exactly-once delivery doesn't exist across a network**; you get at-least-once plus **idempotent consumers** (dedupe by message/idempotency key stored with a unique constraint).
- Distributed transactions: avoid 2PC. Use the **saga** pattern (each step has a compensating action) or keep the data in one database.

### Event-driven systems and Kafka
- A **topic** is split into **partitions**; order is guaranteed **only within a partition**, so pick a partition key that matches the ordering you need (e.g. `order_id`).
- **Consumer groups:** each partition goes to one consumer in the group; parallelism ≤ partition count.
- [ ] Consumers are idempotent and commit offsets **after** processing.
- [ ] Poison messages go to a **dead-letter topic** after N retries.
- [ ] **Outbox pattern:** write the business row and an `outbox` row in one DB transaction; a relay publishes outbox rows to Kafka. This avoids "saved to DB but event lost" (or the reverse).
- [ ] Schemas for events (JSON Schema / Avro / Protobuf) with a compatibility rule; events are facts in past tense (`order.placed`).
- Kafka is for high-volume streams and many independent consumers. For simple background jobs a queue is enough.

### Redis: what it's good for and its limits
- Good for: cache, rate limiting, distributed locks (short, with a TTL and a fencing token for anything critical), session store, leaderboards (sorted sets), queues (lists/streams), pub/sub (fire-and-forget), counters.
- Limits: memory-bound; persistence (RDB/AOF) can lose recent writes; single-threaded command execution means one slow command (`KEYS *`, big `SMEMBERS`) blocks everyone. Use `SCAN`, keep values small, set TTLs. Not your source of truth.

### Monolith vs microservices
- **Start with a modular monolith:** one deployable, clear internal modules with their own interfaces and tables, enforced boundaries.
- Split a service out only for a concrete reason: a part that needs to scale or deploy independently, a separate team, a different runtime or security boundary.
- [ ] Each service owns its data; no other service reads its tables directly.
- [ ] Communication: synchronous HTTP/gRPC for queries that need an answer now; events for "something happened".
- [ ] You now need: service discovery, distributed tracing, contract tests, versioned APIs, per-service CI/CD. If you don't have those, you have a distributed monolith.

### Containers and Kubernetes basics
- [ ] Image: small base, pinned tag, non-root user, one process, config via env, logs to stdout.
- [ ] **Deployment** with ≥ 2 replicas, **liveness** probe (restart if stuck) and **readiness** probe (route traffic only when ready), resource **requests and limits**.
- [ ] **HPA** scales on CPU/memory or a custom metric (queue depth, RPS).
- [ ] Secrets from a secret manager / `Secret` objects, not baked into images or plain `ConfigMap`s.
- [ ] `PodDisruptionBudget` and rolling updates (`maxUnavailable: 0`) for zero-downtime deploys.
- For a solo or small project, a PaaS (Fly.io, Render, Railway, Cloud Run, Vercel + managed DB) is usually the right answer; know Kubernetes concepts, don't run a cluster you don't need.

### Observability
- **Logs** (structured JSON, request ID), **metrics** (rate, errors, duration per endpoint; saturation of DB/queue), **traces** (OpenTelemetry across services and to the DB/LLM).
- [ ] An **SLO** for the main flow (e.g. 99.5% of requests < 500 ms over 30 days) and alerts on burning the error budget, not on every blip.
- [ ] Dashboards show the numbers you wrote in section 0.

---

## Part 3: low-level design
- Draw the modules and their interfaces before coding a feature that spans layers: which module owns which data, who calls whom, what the contracts are (types / OpenAPI).
- Classes and functions follow `CODE_QUALITY.md` (single responsibility, dependency inversion, design patterns only where they pay for themselves).
- Model the domain with types that make invalid states unrepresentable (state machines for statuses: `draft → sent → paid`, with allowed transitions in one place).
- Write the sequence for the main use case: request → validation → service → repository → external calls → response, including what happens on each failure.

## Write it down
- `ARCHITECTURE.md`: the diagram, the numbers from section 0, the bottleneck you expect first, and how caching, rate limiting, data ownership and cost caps work.
- An ADR for each choice that would be expensive to undo (database, queue, sync vs async, monolith vs service, consistency model).
- Proof: a load test (k6 / locust) at expected peak × 2 with p50/p95/p99 and error rate, kept in the repo.
