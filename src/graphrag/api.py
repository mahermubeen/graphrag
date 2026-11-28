"""HTTP API. Clients only ever talk to this backend; the OpenRouter key, the
database and Redis stay server-side. Every route under /v1 needs an API key,
is rate limited per workspace, and runs its queries under row level security."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from typing import Annotated, Any, Literal
from uuid import UUID

import redis
from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from graphrag import auth, keys
from graphrag.answer import QueryService
from graphrag.auth import Principal
from graphrag.budget import Budget, BudgetExceeded
from graphrag.config import Settings
from graphrag.db import Conn, tenant_tx
from graphrag.documents import UnsupportedFile, parse_upload, safe_title
from graphrag.ingest import Ingestor
from graphrag.llm import InsufficientCredits, LLMError
from graphrag.ratelimit import RateLimiter

log = logging.getLogger("graphrag.api")

UI_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@dataclass
class Services:
    settings: Settings
    pool: ConnectionPool[Conn]
    redis: redis.Redis | None
    ingestor: Ingestor
    queries: QueryService
    budget: Budget
    api_limiter: RateLimiter | None
    query_limiter: RateLimiter | None


class Problem(Exception):
    """An RFC 9457 problem response."""

    def __init__(self, status: int, title: str, detail: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(detail)
        self.status, self.title, self.detail, self.headers = status, title, detail, headers or {}


class QueryIn(BaseModel):
    question: str = Field(min_length=1, max_length=10_000)
    mode: Literal["rag", "graphrag"] = "graphrag"


def problem_response(
    request: Request,
    status: int,
    title: str,
    detail: str,
    *,
    headers: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": "about:blank",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": request.url.path,
    }
    body.update(extra or {})
    return JSONResponse(body, status_code=status, headers=headers, media_type="application/problem+json")


# --------------------------------------------------------------- dependencies
def get_services(request: Request) -> Services:
    services: Services = request.app.state.services()
    return services


Svc = Annotated[Services, Depends(get_services)]


def enforce_limit(limiter: RateLimiter | None, key: str, *, fail_open: bool) -> None:
    if limiter is None:
        return
    try:
        d = limiter.allow(key)
    except redis.RedisError as e:
        log.warning("rate limiter unavailable (fail_open=%s): %s", fail_open, type(e).__name__)
        if fail_open:
            return
        raise Problem(
            503, "Service unavailable", "rate limiting is temporarily unavailable", {"Retry-After": "5"}
        ) from e
    if not d.allowed:
        retry = max(1, -(-d.retry_after_ms // 1000))
        raise Problem(
            429,
            "Too many requests",
            "rate limit exceeded",
            {"Retry-After": str(retry), "RateLimit-Limit": str(d.limit), "RateLimit-Remaining": "0"},
        )


def current_key(request: Request, s: Svc) -> Principal:
    header = request.headers.get("authorization", "")
    key = header[7:].strip() if header.lower().startswith("bearer ") else ""
    principal = auth.resolve(s.pool, key) if key else None
    if principal is None:
        raise Problem(
            401,
            "Unauthorized",
            "missing, invalid, revoked or expired API key",
            {"WWW-Authenticate": "Bearer"},
        )
    enforce_limit(s.api_limiter, f"api:{principal.workspace_id}", fail_open=True)
    return principal


def require(scope: str) -> Callable[[Principal], Principal]:
    """Dependency: the caller's key must carry `scope`."""

    def dependency(principal: Annotated[Principal, Depends(current_key)]) -> Principal:
        if not principal.has(scope):
            raise Problem(
                403,
                "Forbidden",
                f"this API key lacks the '{scope}' scope",
                {"WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{scope}"'},
            )
        return principal

    return dependency


ReadKey = Annotated[Principal, Depends(require("read"))]
WriteKey = Annotated[Principal, Depends(require("write"))]
QueryKey = Annotated[Principal, Depends(require("query"))]
AdminKey = Annotated[Principal, Depends(require("admin"))]
router = APIRouter()


# --------------------------------------------------------------------- routes
@router.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
def readyz(s: Svc) -> JSONResponse:
    checks = {"database": "ok", "redis": "ok"}
    try:
        with s.pool.connection(timeout=2) as conn:
            conn.execute("select 1")
    except Exception:
        checks["database"] = "down"
    try:
        if s.redis is not None:
            s.redis.ping()
    except redis.RedisError:
        checks["redis"] = "down"
    return JSONResponse(checks, status_code=200 if all(v == "ok" for v in checks.values()) else 503)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> HTMLResponse:
    html = resources.files("graphrag").joinpath("static/index.html").read_text(encoding="utf-8")
    return HTMLResponse(html, headers=UI_HEADERS)


@router.post("/v1/documents", status_code=202)
async def upload_document(
    background: BackgroundTasks,
    s: Svc,
    key: WriteKey,
    file: Annotated[UploadFile, File()],
    title: Annotated[str | None, Form(max_length=300)] = None,
) -> JSONResponse:
    ws = key.workspace_id
    data = await file.read(s.settings.max_upload_bytes + 1)
    if len(data) > s.settings.max_upload_bytes:
        raise Problem(413, "File too large", f"the limit is {s.settings.max_upload_bytes} bytes")
    try:
        parsed = parse_upload(file.filename, data)
    except UnsupportedFile as e:
        raise Problem(415, "Unsupported file", str(e)) from e
    result = s.ingestor.submit(ws, safe_title(title or file.filename), parsed)
    if result.created:
        background.add_task(_process_safely, s, ws, result.id)
    return JSONResponse(
        {"id": str(result.id), "status": result.status, "duplicate": not result.created},
        status_code=202 if result.created else 200,
        headers={"Location": f"/v1/documents/{result.id}"},
    )


@router.get("/v1/documents")
def list_documents(
    s: Svc,
    key: ReadKey,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    before: Annotated[datetime | None, Query()] = None,
) -> dict[str, Any]:
    ws = key.workspace_id
    with tenant_tx(s.pool, ws) as conn:
        rows = conn.execute(
            "select id, title, mime, status, error, created_at from documents"
            " where (%(before)s::timestamptz is null or created_at < %(before)s)"
            " order by created_at desc, id limit %(limit)s",
            {"before": before, "limit": limit + 1},
        ).fetchall()
    items = [{**r, "id": str(r["id"]), "created_at": _iso(r["created_at"])} for r in rows[:limit]]
    return {"data": items, "nextCursor": items[-1]["created_at"] if len(rows) > limit else None}


@router.get("/v1/documents/{document_id}")
def get_document(document_id: UUID, s: Svc, key: ReadKey) -> dict[str, Any]:
    ws = key.workspace_id
    with tenant_tx(s.pool, ws) as conn:
        row = conn.execute(
            "select d.id, d.title, d.mime, d.status, d.error, d.created_at,"
            " (select count(*) from chunks c where c.document_id = d.id) as chunks"
            " from documents d where d.id = %s",
            (document_id,),
        ).fetchone()
    if row is None:  # also what another workspace's ID looks like
        raise Problem(404, "Not found", "no such document")
    return {**row, "id": str(row["id"]), "created_at": _iso(row["created_at"])}


@router.delete("/v1/documents/{document_id}", status_code=204)
def delete_document(document_id: UUID, s: Svc, key: WriteKey) -> Response:
    ws = key.workspace_id
    outcome = s.ingestor.delete(ws, document_id)
    if outcome == "not_found":
        raise Problem(404, "Not found", "no such document")
    if outcome == "busy":
        raise Problem(
            409, "Conflict", "the document is being processed; try again shortly", {"Retry-After": "30"}
        )
    return Response(status_code=204)


@router.post("/v1/query")
def query(body: QueryIn, s: Svc, key: QueryKey) -> dict[str, Any]:
    ws = key.workspace_id
    limit = s.settings.max_question_chars
    if len(body.question) > limit:
        raise Problem(422, "Invalid request", f"questions are limited to {limit} characters")
    enforce_limit(s.query_limiter, f"query:{ws}", fail_open=False)  # paid route: fail closed
    try:
        return s.queries.ask(ws, body.question, body.mode).to_dict()
    except BudgetExceeded as e:
        if e.global_cap:
            raise Problem(503, "AI temporarily unavailable", e.reason, {"Retry-After": "3600"}) from e
        raise Problem(429, "Quota reached", e.reason, {"Retry-After": "3600"}) from e
    except InsufficientCredits as e:
        raise Problem(503, "AI temporarily unavailable", "the AI provider budget is used up") from e
    except LLMError as e:
        log.warning("llm error: %s", e)
        raise Problem(502, "AI provider error", "the AI provider failed; try again") from e


@router.get("/v1/usage")
def usage(s: Svc, key: ReadKey) -> dict[str, Any]:
    ws = key.workspace_id
    used, quota = s.budget.tokens_today(ws)
    with tenant_tx(s.pool, ws) as conn:
        row = conn.execute(
            "select coalesce(sum(cost_usd), 0)::text as cost from usage"
            " where at >= date_trunc('month', now())"
        ).fetchone()
    return {
        "tokens_today": used,
        "daily_token_quota": quota,
        "cost_this_month_usd": row["cost"] if row else "0",
    }


class KeyIn(BaseModel):
    label: str = Field(default="", max_length=100)
    scopes: list[str] = Field(min_length=1, max_length=4)
    expires_in_days: int | None = Field(default=None, ge=1, le=keys.MAX_EXPIRY_DAYS)


class RotateIn(BaseModel):
    grace_hours: int = Field(default=24, ge=0, le=keys.MAX_GRACE_HOURS)


def _key_json(info: keys.KeyInfo) -> dict[str, Any]:
    return {
        "id": str(info.id),
        "label": info.label,
        "prefix": info.prefix,
        "scopes": info.scopes,
        "created_at": _iso(info.created_at) if info.created_at else None,
        "last_used_at": _iso(info.last_used_at) if info.last_used_at else None,
        "expires_at": _iso(info.expires_at) if info.expires_at else None,
        "revoked_at": _iso(info.revoked_at) if info.revoked_at else None,
    }


@router.get("/v1/keys")
def list_api_keys(s: Svc, key: AdminKey) -> dict[str, Any]:
    return {"data": [_key_json(k) for k in keys.list_keys(s.pool, key.workspace_id)]}


@router.post("/v1/keys", status_code=201)
def create_api_key(body: KeyIn, s: Svc, key: AdminKey) -> JSONResponse:
    try:
        info, raw = keys.create_key(
            s.pool,
            key.workspace_id,
            caller_scopes=key.scopes,
            label=body.label,
            scopes=body.scopes,
            expires_in_days=body.expires_in_days,
        )
    except keys.ScopeEscalationError as e:
        raise Problem(403, "Forbidden", str(e)) from e
    except keys.KeyPolicyError as e:
        raise Problem(422, "Invalid request", str(e)) from e
    return JSONResponse(
        {**_key_json(info), "key": raw}, status_code=201, headers={"Cache-Control": "no-store"}
    )


@router.post("/v1/keys/{key_id}/rotate", status_code=201)
def rotate_api_key(key_id: UUID, body: RotateIn, s: Svc, key: AdminKey) -> JSONResponse:
    result = keys.rotate_key(s.pool, key.workspace_id, key_id, body.grace_hours)
    if result is None:
        raise Problem(404, "Not found", "no active key with that ID")
    info, raw = result
    return JSONResponse(
        {**_key_json(info), "key": raw, "old_key_expires_in_hours": body.grace_hours},
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/v1/keys/{key_id}", status_code=204)
def revoke_api_key(key_id: UUID, s: Svc, key: AdminKey) -> Response:
    outcome = keys.revoke_key(s.pool, key.workspace_id, key_id)
    if outcome == "not_found":
        raise Problem(404, "Not found", "no active key with that ID")
    if outcome == "last_admin":
        raise Problem(
            409, "Conflict", "this is the workspace's last admin key; create another admin key first"
        )
    return Response(status_code=204)


# ------------------------------------------------------------------------ app
def create_app(services_factory: Callable[[], Services], *, eager: bool = False) -> FastAPI:
    """`services_factory` runs once. With eager=False (tests) that happens on
    first use; with eager=True (the real app) at startup, so bad configuration,
    an unreachable database or a privileged DB role stop the process right away."""
    cache: dict[str, Services] = {}

    def services() -> Services:
        if "s" not in cache:
            cache["s"] = services_factory()
        return cache["s"]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if eager:
            services()
        yield

    app = FastAPI(title="graphrag", version="0.1.0", docs_url="/docs", redoc_url=None, lifespan=lifespan)
    app.state.services = services
    app.include_router(router)
    _install_error_handlers(app)
    return app


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def _on_problem(request: Request, exc: Problem) -> JSONResponse:
        return problem_response(request, exc.status, exc.title, exc.detail, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _on_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"field": ".".join(str(p) for p in e.get("loc", [])[1:]), "message": e.get("msg", "")}
            for e in exc.errors()
        ][:20]
        return problem_response(
            request, 422, "Invalid request", "the request failed validation", extra={"errors": errors}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _on_http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return problem_response(request, exc.status_code, "Error", str(exc.detail))

    @app.exception_handler(Exception)
    async def _on_error(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s", request.url.path)
        return problem_response(request, 500, "Internal error", "something went wrong; it has been logged")


def _iso(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _process_safely(s: Services, ws: UUID, document_id: UUID) -> None:
    try:
        s.ingestor.process(ws, document_id)
    except Exception:
        log.exception("background ingest crashed for %s", document_id)
