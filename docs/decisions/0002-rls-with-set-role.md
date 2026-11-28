# 0002: Tenant isolation with row level security and SET LOCAL ROLE

- Status: accepted
- Date: 2026-11-28

## Context
Every table holds data for many workspaces. A single query that forgets `WHERE workspace_id = ...` would leak another tenant's documents, and in a RAG system those documents go straight into a prompt.

## Decision
- Every table with workspace data has RLS enabled and a policy `workspace_id = app_workspace_id()`, with `WITH CHECK` on writes.
- Requests run in `tenant_tx`: `SET LOCAL ROLE graphrag_app` (a `NOLOGIN` role, not the table owner, no `BYPASSRLS`) and `set_config('app.workspace_id', <id from the verified API key>, true)`. Both are scoped to the transaction, so pooled connections can't carry them over.
- `app_workspace_id()` returns null when unset, so a missing setting means zero rows, not an error and not all rows.
- `graphrag_app` gets only the privileges it needs (e.g. no `DELETE` on `usage`, no DDL).

## Alternatives considered
- `WHERE workspace_id = ...` in every query: one forgotten clause is a breach; no defence in depth.
- A database or schema per tenant: strong isolation, but migrations and connections multiply.
- A separate login role for the app: stronger (the app couldn't `RESET ROLE`), recommended in production; `SET LOCAL ROLE` keeps local setup to one connection string.

## Consequences
- Tested in `tests/test_rls.py`: cross-tenant reads, writes, moves, updates and deletes all fail or touch zero rows; DDL is refused.
- Code paths that must cross tenants (`system_tx`) are few and named in `AGENTS.md`.
