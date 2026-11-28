# Security

## Reporting a vulnerability

Please report privately via GitHub → Security → "Report a vulnerability". Don't open a public issue. You'll get a reply within 7 days.

## Risks considered

| Risk | How it's handled |
|---|---|
| Secrets | OpenRouter key and DB URL from the environment (`.env.example`); `.env*` gitignored; gitleaks in pre-commit and CI. The key never reaches the browser: the UI only calls this API. |
| Authentication | API keys `grk_` + 32 random bytes, shown once, stored as SHA-256, revocable (`revoked_at`), `last_used_at` tracked (`auth.py`). |
| Tenant isolation (IDOR) | Row level security on every table, requests run as `graphrag_app` with the workspace set per transaction (`db.tenant_tx`, migration 0001). Other workspaces' IDs return 404. Tests: `tests/test_rls.py`, `test_other_workspace_documents_are_404`. |
| SQL injection | Parameterised queries only; table names in tests via `psycopg.sql.Identifier`; filters/sorts aren't user-controlled. |
| Prompt injection via documents | Documents are delimited `<passage>` / `<source>` blocks, the prompts say they're data, closing tags inside text are neutralised, there are no tools or side effects, and output is schema-validated. Eval set `injection` includes a planted instruction in `evals/corpus/vendor-notes.md`. |
| Hallucinated answers / sources | Citations must be IDs we sent; uncited answers become refusals (ADR 0003). Eval set `refuse`. |
| Cost abuse | Per-workspace rate limit (fail-closed), daily token quota, global monthly cap, kill switch, OpenRouter key limit, question length limit, `max_tokens` on every call. Tests in `test_pipeline.py` / `test_api.py`. |
| Uploads | Size limit read with a cap, type by content (PDF magic bytes, UTF-8 text, no NUL), PDF page limit, titles stripped of paths and odd characters, stored in the DB not on disk. |
| XSS | The UI renders all model and document text with `textContent`; CSP with `frame-ancestors 'none'`, `nosniff`, `no-referrer`. |
| Error leakage | RFC 9457 problem responses; unhandled errors return a generic 500 and are logged (`test_unhandled_errors_do_not_leak`). Provider errors are summarised. |
| Resource exhaustion | `statement_timeout` 15 s, pool size cap, HTTP timeouts and retry caps to OpenRouter, Redis socket timeouts, subgraph depth and node caps. |
| Data deletion | `DELETE /v1/documents/{id}` removes the document, its chunks, relations and entities no other document mentions; cached answers are keyed by the document-set version, so none survive the deletion (`test_deleting_a_document_invalidates_cached_answers`). |
| Dependencies | `uv.lock`; pip-audit and bandit in the gate; Dependabot; CodeQL. |
| Container | Slim image, non-root user, read-only filesystem in compose, Postgres and Redis not published, API bound to 127.0.0.1. |

## Break-it passes
- 2026-11-28, local, automated: cross-tenant reads/writes/updates/deletes/moves, unset tenant, forged tenant ID, DDL as the app role, missing/garbage/revoked keys, oversized and mistyped uploads, path-like filenames, invalid cursors, long questions, rate-limit exhaustion, Redis down (reads fail open, queries fail closed), quota and kill switch, provider 402/429/5xx/timeouts, malformed model JSON, invented citations, `</source>` inside documents. Each is a test.
- Pending: live prompt-injection results with real models (eval set `injection`).

## Known gaps
- The app switches role with `SET LOCAL ROLE`; a code-execution bug in the app could `RESET ROLE`. Production should connect with a separate login role that has no table ownership.
- No per-key scopes (every key is full access to its workspace) and no key rotation endpoint yet.
