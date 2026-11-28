-- 1. Restricted runtime. The app can now connect as a login role that is only
--    a member of graphrag_app (see `graphrag create-app-login`). The few
--    operations that must cross tenants run through these SECURITY DEFINER
--    functions, owned by the migration owner, each doing one narrow thing.
--    Nothing else at runtime needs owner rights.

-- 2. Scoped, expiring keys. Existing keys keep full access.
alter table api_keys
  add column scopes text[] not null default '{read,write,query,admin}'
    check (scopes <@ array['read', 'write', 'query', 'admin'] and cardinality(scopes) > 0),
  add column expires_at timestamptz,
  add column prefix text not null default '' check (char_length(prefix) <= 16);

-- Column-level privileges: the app can manage its workspace's keys (RLS still
-- scopes rows by workspace) but can never read key hashes.
revoke select on api_keys from graphrag_app;
grant select (id, workspace_id, label, prefix, scopes, created_at, last_used_at, expires_at, revoked_at)
  on api_keys to graphrag_app;
grant insert (workspace_id, key_hash, label, prefix, scopes, expires_at) on api_keys to graphrag_app;
grant update (revoked_at, expires_at) on api_keys to graphrag_app;

create function auth_resolve_key(p_hash bytea)
  returns table (workspace_id uuid, key_id uuid, scopes text[])
  language sql volatile security definer
  set search_path = public, pg_temp
  as $$
    update api_keys k
       set last_used_at = now()
     where k.key_hash = p_hash
       and k.revoked_at is null
       and (k.expires_at is null or k.expires_at > now())
    returning k.workspace_id, k.id, k.scopes
  $$;

create function global_month_spend() returns numeric
  language sql stable security definer
  set search_path = public, pg_temp
  as $$ select coalesce(sum(cost_usd), 0) from usage where at >= date_trunc('month', now()) $$;

create function workspaces_with_pending() returns setof uuid
  language sql stable security definer
  set search_path = public, pg_temp
  as $$ select distinct workspace_id from documents where status = 'pending' $$;

create function reclaim_stale_documents(p_minutes int) returns int
  language sql volatile security definer
  set search_path = public, pg_temp
  as $$
    with reclaimed as (
      update documents
         set status = 'pending', processing_started_at = null,
             error = 'processing was interrupted; retrying'
       where status = 'processing'
         and processing_started_at < now() - make_interval(mins => p_minutes)
      returning 1
    )
    select count(*)::int from reclaimed
  $$;

revoke all on function auth_resolve_key(bytea), global_month_spend(), workspaces_with_pending(),
  reclaim_stale_documents(int) from public;
grant execute on function auth_resolve_key(bytea), global_month_spend(), workspaces_with_pending(),
  reclaim_stale_documents(int) to graphrag_app;

-- 3. Entity aliases: other names that resolve to the same entity.
--    source: 'name' (the entity's own normalised name), 'llm' (another name the
--    passage used, validated in code), 'core' (name without generic words like
--    "team"/"service"; only merges when entity types are compatible).
create table entity_aliases (
  workspace_id uuid not null references workspaces(id) on delete cascade,
  alias_norm text not null check (char_length(alias_norm) between 1 and 200),
  entity_id bigint not null references entities(id) on delete cascade,
  source text not null check (source in ('name', 'llm', 'core')),
  primary key (workspace_id, alias_norm)
);
create index on entity_aliases (entity_id);

alter table entity_aliases enable row level security;
create policy tenant on entity_aliases for all to graphrag_app
  using (workspace_id = app_workspace_id()) with check (workspace_id = app_workspace_id());
grant select, insert, delete on entity_aliases to graphrag_app;
grant update (entity_id) on entity_aliases to graphrag_app;

insert into entity_aliases (workspace_id, alias_norm, entity_id, source)
  select workspace_id, norm_name, id, 'name' from entities
  on conflict do nothing;
