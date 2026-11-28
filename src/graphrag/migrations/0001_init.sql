-- GraphRAG schema. Every table that holds workspace data has row level
-- security, scoped by app_workspace_id(). Requests run as graphrag_app (no
-- BYPASSRLS, not the table owner), set per transaction by graphrag.db.

create extension if not exists vector;

do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'graphrag_app') then
    create role graphrag_app nologin;
  end if;
end
$$;
grant graphrag_app to current_user;

-- The tenant for the current transaction, or null (= no rows) when unset.
create function app_workspace_id() returns uuid
  language sql stable
  as $$ select nullif(current_setting('app.workspace_id', true), '')::uuid $$;

create table workspaces (
  id uuid primary key default gen_random_uuid(),
  name text not null check (char_length(name) between 1 and 100),
  daily_token_quota bigint not null default 200000 check (daily_token_quota > 0),
  created_at timestamptz not null default now()
);

create table api_keys (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  key_hash bytea not null unique,
  label text not null default '' check (char_length(label) <= 100),
  created_at timestamptz not null default now(),
  last_used_at timestamptz,
  revoked_at timestamptz
);
create index on api_keys (workspace_id);

create table documents (
  id uuid primary key default gen_random_uuid(),
  workspace_id uuid not null references workspaces(id) on delete cascade,
  title text not null check (char_length(title) between 1 and 300),
  content_hash bytea not null,
  mime text not null check (mime in ('text/plain', 'text/markdown', 'application/pdf')),
  status text not null default 'pending' check (status in ('pending', 'processing', 'ready', 'failed')),
  error text check (char_length(error) <= 1000),
  created_at timestamptz not null default now(),
  unique (workspace_id, content_hash)
);
create index on documents (workspace_id, created_at desc);

create table chunks (
  id bigint generated always as identity primary key,
  workspace_id uuid not null references workspaces(id) on delete cascade,
  document_id uuid not null references documents(id) on delete cascade,
  ord int not null check (ord >= 0),
  content text not null check (char_length(content) between 1 and 20000),
  token_count int not null check (token_count > 0),
  tsv tsvector generated always as (to_tsvector('english', content)) stored,
  embedding vector(1536),
  unique (document_id, ord)
);
create index on chunks (workspace_id);
create index on chunks using gin (tsv);
create index on chunks using hnsw (embedding vector_cosine_ops);

-- Entities are merged per workspace by normalised name; the first type seen wins.
create table entities (
  id bigint generated always as identity primary key,
  workspace_id uuid not null references workspaces(id) on delete cascade,
  name text not null check (char_length(name) between 1 and 200),
  norm_name text not null check (char_length(norm_name) between 1 and 200),
  type text not null check (char_length(type) between 1 and 50),
  description text not null default '' check (char_length(description) <= 500),
  unique (workspace_id, norm_name)
);

create table relations (
  id bigint generated always as identity primary key,
  workspace_id uuid not null references workspaces(id) on delete cascade,
  src_id bigint not null references entities(id) on delete cascade,
  dst_id bigint not null references entities(id) on delete cascade,
  type text not null check (char_length(type) between 1 and 80),
  chunk_id bigint not null references chunks(id) on delete cascade,
  check (src_id <> dst_id),
  unique (src_id, dst_id, type, chunk_id)
);
create index on relations (workspace_id);
create index on relations (src_id);
create index on relations (dst_id);

create table chunk_entities (
  chunk_id bigint not null references chunks(id) on delete cascade,
  entity_id bigint not null references entities(id) on delete cascade,
  workspace_id uuid not null references workspaces(id) on delete cascade,
  primary key (chunk_id, entity_id)
);
create index on chunk_entities (entity_id);
create index on chunk_entities (workspace_id);

create table usage (
  id bigint generated always as identity primary key,
  workspace_id uuid not null references workspaces(id) on delete cascade,
  at timestamptz not null default now(),
  kind text not null check (kind in ('embed', 'extract', 'answer')),
  model text not null check (char_length(model) <= 200),
  prompt_tokens int not null default 0 check (prompt_tokens >= 0),
  completion_tokens int not null default 0 check (completion_tokens >= 0),
  cost_usd numeric(12, 6) not null default 0 check (cost_usd >= 0)
);
create index on usage (workspace_id, at);
create index on usage (at);

-- Row level security --------------------------------------------------------
alter table workspaces enable row level security;
alter table api_keys enable row level security;
alter table documents enable row level security;
alter table chunks enable row level security;
alter table entities enable row level security;
alter table relations enable row level security;
alter table chunk_entities enable row level security;
alter table usage enable row level security;

create policy tenant on workspaces for all to graphrag_app
  using (id = app_workspace_id()) with check (id = app_workspace_id());
create policy tenant on api_keys for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
create policy tenant on documents for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
create policy tenant on chunks for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
create policy tenant on entities for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
create policy tenant on relations for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
create policy tenant on chunk_entities for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
create policy tenant on usage for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());

grant usage on schema public to graphrag_app;
grant select, update on workspaces to graphrag_app;
grant select on api_keys to graphrag_app;
grant select, insert, update, delete on documents, chunks, entities, relations, chunk_entities to graphrag_app;
grant select, insert on usage to graphrag_app;
grant execute on function app_workspace_id() to graphrag_app;
