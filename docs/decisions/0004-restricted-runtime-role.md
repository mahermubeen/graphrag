# 0004: The runtime connects as a restricted login; cross-tenant needs are definer functions

- Status: accepted (extends 0002)
- Date: 2026-11-29

## Context
ADR 0002 isolates tenants with row level security and `SET LOCAL ROLE graphrag_app` per transaction. The connection itself was the table owner, so a code-execution bug could `RESET ROLE` and read every tenant. Four runtime paths also used the owner on purpose: API-key lookup (before the tenant is known), the global monthly spend, the worker's scan for pending documents, and reclaiming interrupted ingests.

## Decision
- `graphrag create-app-login NAME` creates a `LOGIN` role with no superuser, `CREATEROLE`, `CREATEDB` or `BYPASSRLS`, whose only privileges come from membership in `graphrag_app`. The password comes from `GRAPHRAG_APP_DB_PASSWORD`, never argv.
- The four cross-workspace operations are `SECURITY DEFINER` functions owned by the migration owner, each doing exactly one narrow thing, with `set search_path = public, pg_temp`, `EXECUTE` revoked from `PUBLIC` and granted to `graphrag_app`: `auth_resolve_key`, `global_month_spend`, `workspaces_with_pending`, `reclaim_stale_documents`.
- With `GRAPHRAG_REQUIRE_RESTRICTED_ROLE=true` the app refuses to start if its role is superuser, has `BYPASSRLS` or owns any table (`db.assert_restricted`), checked at startup.
- Owner credentials (`GRAPHRAG_ADMIN_DATABASE_URL`) are used only by migrations and admin CLI commands; in Docker they exist only in the one-shot `migrate` service.
- `api_keys.key_hash` gets no `SELECT` grant for the app role; only the definer function compares hashes.

## Alternatives considered
- Keep the owner connection and rely on code review: one bug away from a cross-tenant leak, and these leaks end up inside model prompts.
- `FORCE ROW LEVEL SECURITY` on all tables and keep connecting as the owner: the owner could still `ALTER TABLE ... NO FORCE`; it doesn't remove the privilege, only the default.
- Separate cross-tenant service with its own credentials: more moving parts for four small queries.

## Consequences
- Tested in `tests/test_restricted_role.py`: after `RESET ROLE` the login sees zero rows in every table; it can't `SET ROLE` to the owner, read key hashes, run DDL or create roles; every runtime path (auth, budget, ingest, worker scan, reclaim, delete) still works.
- Every new cross-workspace need is a new definer function plus a test, which keeps that surface visible and small.
- Local development defaults to one URL (owner) for convenience; the guarantee applies where `GRAPHRAG_REQUIRE_RESTRICTED_ROLE=true`.
