# Databases

The database is the last line of defence and the hardest thing to change later. Put rules that must always hold (ownership, uniqueness, valid ranges, who can see a row) in the database itself, not only in application code.

## 1. Schema design
- [ ] Start normalised (3NF): one fact in one place. Denormalise later **on purpose**, for a measured read path, and write down how the copy stays in sync.
- [ ] Every table has a primary key: `bigint generated always as identity` or `uuid` (v7 / `gen_random_uuid()`). Don't expose sequential IDs where guessing them would help an attacker; authorisation must not depend on IDs being secret anyway.
- [ ] Relationships use foreign keys with an explicit `on delete` (`cascade`, `restrict` or `set null`) chosen per relationship.
- [ ] Many-to-many goes through a join table with a composite primary key or unique constraint.
- [ ] Name things consistently: `snake_case`, plural or singular tables (pick one), `<table>_id` for foreign keys, `created_at` / `updated_at`.

## 2. Constraints: let the database say no
- [ ] `NOT NULL` unless null genuinely means something.
- [ ] `UNIQUE` for natural keys (email per tenant, slug per workspace); the app's "check then insert" is a race, the constraint is not.
- [ ] `CHECK` for ranges and enums (`amount_cents >= 0`, `status in ('draft','sent','paid')`) or a Postgres `enum` / lookup table.
- [ ] Exclusion constraints for "no overlapping bookings" style rules.
- [ ] Handle constraint violations in code and map them to `409 Conflict` / `422`, don't let them surface as `500`.

## 3. Types
- Time: `timestamptz`, stored in UTC. Never `timestamp` without time zone for real events.
- Money: integer minor units (`amount_cents bigint`) or `numeric(12,2)`. Never `float`/`real`.
- Text: `text` with a `CHECK (char_length(x) <= n)` instead of arbitrary `varchar(255)`.
- Semi-structured data: `jsonb`, validated in code; promote fields to columns once you filter or join on them.
- Vectors (embeddings): `pgvector` `vector(n)` with an HNSW or IVFFlat index; record which model produced them.

## 4. Migrations
- [ ] Every schema change is a migration file in the repo (plain SQL, or the framework's tool). No hand changes in production.
- [ ] Migrations are **forward-only and never edited after they've run anywhere shared**. Fix mistakes with a new migration.
- [ ] Zero-downtime pattern for live systems: **expand** (add nullable column / new table) → deploy code that writes both → backfill in batches → switch reads → **contract** (drop old column) in a later release.
- [ ] Long operations: `create index concurrently`, add constraints as `NOT VALID` then `VALIDATE`, backfill in batches, set `lock_timeout`.
- [ ] Tested on a copy of production-shaped data; rollback or roll-forward plan written down.

## 5. Transactions, isolation and concurrency
- [ ] Writes that must succeed or fail together run in one transaction. Keep transactions short; no network calls (HTTP, LLM, email) inside them.
- [ ] Know your isolation level (Postgres default: `READ COMMITTED`). Use `SERIALIZABLE` (with retry on serialisation failure) or explicit locks when correctness depends on reading then writing.
- [ ] **Pessimistic locking:** `SELECT ... FOR UPDATE` on the rows you'll change (balances, stock, seat counts). `SKIP LOCKED` for job queues.
- [ ] **Optimistic locking:** a `version` column, `UPDATE ... WHERE id = $1 AND version = $2`, retry or `409` on zero rows.
- [ ] Atomic updates over read-modify-write: `UPDATE stock SET qty = qty - $1 WHERE id = $2 AND qty >= $1`.
- [ ] Idempotency keys stored with a unique constraint for retry-prone writes (payments, webhooks).

## 6. Row Level Security (RLS)
RLS makes the database enforce "you can only see your rows" even if a query in the app forgets the `WHERE`. It is **mandatory** when the database is reachable from clients (Supabase, PostgREST, Hasura) and strongly recommended for multi-tenant backends.

- [ ] `alter table <t> enable row level security;` on **every** table that holds user or tenant data, in the same migration that creates it. A table without RLS in an exposed schema is readable by anyone with the public key.
- [ ] With RLS on and no policy, nothing is allowed (deny by default). Add one policy per operation you need: `for select`, `for insert`, `for update`, `for delete`.
- [ ] `USING (...)` decides which existing rows are visible/changeable; `WITH CHECK (...)` decides what new or updated rows may look like. Writes need `WITH CHECK`, or a user can insert rows owned by someone else.
- [ ] Policies are simple and indexed: `owner_id = auth.uid()` or `workspace_id = current_setting('app.workspace_id')::uuid`, with an index on that column. Wrap function calls as `(select auth.uid())` so they run once per query, not per row.
- [ ] Membership checks (`exists (select 1 from members where ...)`) live in a `security definer` function with a fixed `search_path`, to avoid recursive policies.
- [ ] Table owners and superusers bypass RLS. The application connects as a role **without** `BYPASSRLS` and not as the table owner; use `alter table ... force row level security` if it must be the owner.
- [ ] Views: create with `security_invoker = true` (Postgres 15+) or they run with the owner's rights and skip RLS.

**Supabase:**
- [ ] `anon` / publishable key in the client is fine **only because** RLS is on. The `service_role` / secret key bypasses RLS and lives only on the backend (server routes, edge functions), never in a browser or mobile bundle.
- [ ] Run the Supabase security and performance advisors after every schema change.
- [ ] Storage buckets have policies too; private by default.

**Plain Postgres (multi-tenant backend):**
```sql
create table documents (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  title text not null check (char_length(title) <= 300),
  created_at timestamptz not null default now()
);
create index on documents (workspace_id);
alter table documents enable row level security;
create policy documents_tenant on documents
  using (workspace_id = current_setting('app.workspace_id', true)::uuid)
  with check (workspace_id = current_setting('app.workspace_id', true)::uuid);
```
Set the tenant per transaction from the authenticated request, never from client input: `select set_config('app.workspace_id', $1, true);` (the `true` scopes it to the transaction, which is safe with connection pools).

**Test it** (see `TESTING.md`): as anonymous, as user A and as user B, try select/insert/update/delete on each table. A reading B's rows, or inserting a row with B's `workspace_id`, must fail.

## 7. Performance
- [ ] Index every column used in `WHERE`, `JOIN` and `ORDER BY` on large tables; composite indexes in the order the query filters. Check with `EXPLAIN (ANALYZE, BUFFERS)`.
- [ ] No N+1 queries: join, `IN (...)` / `= any($1)`, or a batch loader.
- [ ] Select only the columns you need; cursor (keyset) pagination instead of deep `OFFSET`.
- [ ] Full-text search: `tsvector` column + GIN index, not `ILIKE '%x%'` on large tables (or `pg_trgm` for fuzzy matching).
- [ ] Precompute expensive aggregates (materialised views, counters updated in the same transaction) instead of computing per request.
- [ ] Watch for unused and duplicate indexes: each one slows writes.

## 8. Connections
- [ ] Use a pool (driver pool, PgBouncer, Supabase pooler). Size it: `pool_size × app instances < max_connections` with headroom.
- [ ] Serverless/edge functions connect through a transaction-mode pooler, not directly.
- [ ] Every query has a timeout (`statement_timeout`), and idle transactions are killed (`idle_in_transaction_session_timeout`).
- [ ] TLS for connections that leave the machine; separate credentials per environment; least-privilege roles (the app can't `DROP`).

## 9. Data lifecycle
- [ ] `created_at`, `updated_at` (trigger or app-managed) on every table; `created_by` where accountability matters.
- [ ] Soft delete (`deleted_at`) only when you need undo or history; remember every query and unique index must account for it (partial index `where deleted_at is null`).
- [ ] Audit log for sensitive changes (permissions, money, deletions).
- [ ] Backups automated with point-in-time recovery where available; **restore tested**; retention matches your privacy policy.
- [ ] Personal data can be exported and deleted per user.

## 10. Choosing a database
| Need | Use |
|---|---|
| Relations, transactions, constraints, most apps | Postgres (default choice) |
| Vectors next to relational data | Postgres + pgvector |
| Cache, counters, rate limits, locks, queues, pub/sub | Redis (not as the source of truth) |
| Flexible documents, no joins, per-document atomicity | MongoDB / DynamoDB, with schema validated in code |
| Event log, streaming between services | Kafka / Redpanda |
| Analytics over large history | ClickHouse / BigQuery / DuckDB |
| Full-text search at scale | Postgres FTS first; Meilisearch / Typesense / OpenSearch when it isn't enough |

Pick the boring default unless a measured need says otherwise, and record the choice as an ADR.
