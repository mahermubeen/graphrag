# API design (REST)

An API is a contract other people's code depends on. Make it predictable, hard to misuse and safe to retry.

## 1. The architecture rule: client → your backend → services
```
browser / mobile app  →  your backend (auth, validation, rate limits, budget caps)  →  Supabase service role, OpenRouter, Vertex AI, OpenAI, S3, Stripe, email/SMS
```
- [ ] Any service that needs a **secret key** or costs money per call is called **only from the backend**. A key in frontend or mobile code is public, whatever the env var is called.
- [ ] Allowed directly from the client: publishable keys designed for it (Supabase anon key **with RLS on**, Stripe publishable key, Maps keys restricted by domain/app), and **presigned URLs** your backend issued for a single upload/download.
- [ ] The backend is where you enforce authentication, authorisation, input validation, rate limits, per-user quotas and spend caps before forwarding.
- [ ] Third-party responses are validated before you use or return them.

## 2. Resources and methods
- Nouns, plural, lowercase, hyphenated: `/v1/workspaces/{workspaceId}/documents`. Nest at most one level; beyond that use filters (`/documents?folderId=`).
- Actions that aren't CRUD: a sub-resource (`POST /invoices/{id}/send`) rather than verbs everywhere.

| Method | Meaning | Safe | Idempotent | Success |
|---|---|---|---|---|
| `GET` | Read | yes | yes | `200` |
| `POST` | Create / run an action | no | no (make it so with an `Idempotency-Key`) | `201` + `Location`, or `202` for async |
| `PUT` | Replace whole resource | no | yes | `200` / `204` |
| `PATCH` | Partial update | no | should be | `200` |
| `DELETE` | Remove | no | yes | `204` (also when already gone, or `404`; pick one) |

- [ ] `GET` never changes state.
- [ ] Clients cannot set server-owned fields (`id`, `ownerId`, `role`, `price`, `createdAt`): accept an explicit allow-listed input schema, not the whole model.

## 3. Status codes
| Code | When |
|---|---|
| `400 Bad Request` | Malformed JSON, wrong types |
| `401 Unauthorized` | Not authenticated / bad or expired token |
| `403 Forbidden` | Authenticated but not allowed |
| `404 Not Found` | Doesn't exist **or** the caller may not know it exists (prefer 404 over 403 for other tenants' objects) |
| `409 Conflict` | Unique constraint, version mismatch, state transition not allowed |
| `413 Content Too Large` | Body/upload over the limit |
| `415 Unsupported Media Type` | Wrong `Content-Type` / file type |
| `422 Unprocessable Content` | Valid JSON that fails validation rules |
| `429 Too Many Requests` | Rate limit or quota hit; include `Retry-After` |
| `500 Internal Server Error` | Bug. Never intentionally. |
| `502` / `503` / `504` | Upstream failed / overloaded or in maintenance (with `Retry-After`) / upstream timed out |

## 4. Errors: one shape everywhere
Use RFC 9457 Problem Details (`Content-Type: application/problem+json`):
```json
{
  "type": "https://example.com/problems/validation",
  "title": "Invalid request",
  "status": 422,
  "detail": "title must be 300 characters or fewer",
  "instance": "/v1/documents",
  "requestId": "req_01H...",
  "errors": [{ "field": "title", "message": "too long" }]
}
```
- [ ] No stack traces, SQL, internal hostnames or file paths. Log them with the `requestId`.
- [ ] Auth errors don't reveal whether an account exists.

## 5. Lists: pagination, filtering, sorting
- [ ] Every list endpoint is paginated with a max page size (e.g. default 20, max 100).
- [ ] **Cursor pagination** for large or live data: `?limit=20&cursor=<opaque>` → `{ "data": [...], "nextCursor": "..." }`. Offset only for small, stable lists.
- [ ] Filters and sort fields are **allow-listed** (`?status=paid&sort=-createdAt`); never pass a raw column name into SQL.
- [ ] Responses for collections are objects (`{ "data": [] }`), not bare arrays, so you can add fields later.

## 6. Idempotency and concurrency
- [ ] `POST`s that create money movements, orders, messages or jobs accept an `Idempotency-Key` header; the server stores key → response (unique constraint) and replays the same response for retries.
- [ ] Concurrent edits: `ETag` on `GET`, `If-Match` on `PUT`/`PATCH`, `412 Precondition Failed` or `409` on mismatch (or a `version` field).
- [ ] Long work returns `202 Accepted` + `Location: /v1/jobs/{id}`; the client polls or gets a webhook/SSE.

## 7. Versioning and evolution
- [ ] Version in the path (`/v1`) or a header; pick one per project.
- [ ] Additive changes (new optional field, new endpoint) are fine in a version. Removing/renaming fields, changing types or meanings needs a new version and a deprecation period (`Deprecation` / `Sunset` headers).
- [ ] Clients must ignore unknown fields; servers must not require new fields from old clients.

## 8. Contract and docs
- [ ] OpenAPI 3.1 spec generated from code (FastAPI, zod-openapi, tRPC/ts-rest, springdoc) or written first; checked in CI.
- [ ] Request and response schemas validated at runtime at the boundary.
- [ ] Examples for every endpoint; error responses documented.
- [ ] Contract tests for clients you don't control (see `TESTING.md`).

## 9. Security and limits (see `SECURITY_CHECKLIST.md`)
- [ ] AuthN on every non-public route; **object-level authZ** on every route that takes an ID.
- [ ] Rate limits per user/API key and per IP (`SYSTEM_DESIGN.md`), quotas on expensive endpoints.
- [ ] Body size limits, upload limits, timeouts; `Content-Type` checked.
- [ ] CORS allow-list; CSRF protection for cookie-authenticated writes.
- [ ] API keys for machine clients: random, shown once, stored **hashed**, scoped, revocable, with last-used time.

## 10. Webhooks you send
- [ ] Signed (HMAC with a per-subscriber secret) with a timestamp; receivers can verify and reject replays.
- [ ] Delivered from a queue with retries, backoff and a dead-letter; each event has a unique ID so receivers can dedupe.
- [ ] Payloads contain IDs and minimal data; receivers fetch details with their own auth.

## 11. Other API styles
- **GraphQL:** limit query depth/complexity, disable introspection in production if not public, authorise per field/resolver, use DataLoader against N+1.
- **gRPC:** for internal service-to-service calls with strict schemas; deadlines on every call.
- **Server-Sent Events / WebSockets:** for streaming (LLM tokens, live updates); auth on connect, heartbeats, backpressure, reconnection.
