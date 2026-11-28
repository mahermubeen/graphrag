"""HTTP behaviour through the real app, with fake models and fake Redis."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from graphrag import keys
from graphrag.answer import QueryService
from graphrag.api import Services, create_app
from graphrag.auth import SCOPES, hash_key
from graphrag.budget import Budget
from graphrag.config import Settings
from graphrag.db import PrivilegedRoleError, admin_tx
from graphrag.ingest import Ingestor
from graphrag.ratelimit import RateLimiter
from tests.conftest import Pool, TwoWorkspaces
from tests.fakes import FakeChat, FakeEmbedder

DOC = b"# Teams\n\nTeam Atlas owns Billing Service.\n\n# Incidents\n\nINC-7 affected Billing Service."


class BrokenRedis(fakeredis.FakeRedis):
    def evalsha(self, *a: Any, **k: Any) -> Any:
        raise redis.ConnectionError("down")

    def register_script(self, script: Any) -> Any:
        def run(keys: Any = None, args: Any = None, client: Any = None) -> Any:
            raise redis.ConnectionError("down")

        return run


def services(
    pool: Any,
    *,
    query_limit: int = 100,
    rds: Any = None,
    quota_budget: Decimal = Decimal("1000"),
    max_upload: int = 10_000,
    ai_enabled: bool = True,
) -> Services:
    rds = rds if rds is not None else fakeredis.FakeRedis()
    chat, emb = FakeChat(), FakeEmbedder()
    budget = Budget(pool, quota_budget, ai_enabled)
    settings = Settings(max_upload_bytes=max_upload, max_question_chars=200)
    return Services(
        settings=settings,
        pool=pool,
        redis=rds,
        ingestor=Ingestor(pool, chat, emb, budget, extract_model="x", chunk_tokens=100, chunk_overlap=10),
        queries=QueryService(pool, chat, emb, budget, rds, answer_model="a", embedding_model="e", top_k=3),
        budget=budget,
        api_limiter=RateLimiter(rds, 1000, 60_000, "t:api:"),
        query_limiter=RateLimiter(rds, query_limit, 60_000, "t:q:"),
    )


Setup = tuple[TestClient, tuple[UUID, str], tuple[UUID, str]]


def client_for(svc: Services) -> TestClient:
    return TestClient(create_app(lambda: svc), raise_server_exceptions=False)


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def setup(pool: Pool, two_workspaces: TwoWorkspaces) -> Setup:
    (a, key_a), (b, key_b) = two_workspaces
    return client_for(services(pool)), (a, key_a), (b, key_b)


def upload(c: TestClient, key: str, name: str = "teams.md", data: bytes = DOC) -> Any:
    return c.post("/v1/documents", headers=auth(key), files={"file": (name, data, "text/markdown")})


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": "Basic x"},
        {"Authorization": "Bearer grk_" + "x" * 43},
    ],
)
def test_requires_valid_api_key(setup: Setup, headers: dict[str, str]) -> None:
    c, *_ = setup
    r = c.get("/v1/documents", headers=headers)
    assert r.status_code == 401
    assert r.headers["content-type"] == "application/problem+json"
    assert r.headers["www-authenticate"] == "Bearer"


def test_revoked_key_rejected(setup: Setup, pool: Pool) -> None:
    c, (_, key_a), _ = setup

    with admin_tx(pool) as conn:
        conn.execute("update api_keys set revoked_at = now() where key_hash = %s", (hash_key(key_a),))
    assert c.get("/v1/documents", headers=auth(key_a)).status_code == 401


def test_upload_process_query_flow(setup: Setup) -> None:
    c, (_, key), _ = setup
    r = upload(c, key)
    assert r.status_code == 202 and r.headers["location"].startswith("/v1/documents/")
    doc_id = r.json()["id"]
    # TestClient runs background tasks before returning
    assert c.get(f"/v1/documents/{doc_id}", headers=auth(key)).json()["status"] == "ready"
    again = upload(c, key, "copy.md")
    assert again.status_code == 200 and again.json() == {"id": doc_id, "status": "ready", "duplicate": True}

    q = c.post(
        "/v1/query", headers=auth(key), json={"question": "Who owns Billing Service?", "mode": "graphrag"}
    )
    assert q.status_code == 200, q.text
    body = q.json()
    assert not body["refused"] and body["citations"] and body["mode"] == "graphrag"
    assert c.get("/v1/usage", headers=auth(key)).json()["tokens_today"] > 0


def test_other_workspace_documents_are_404(setup: Setup) -> None:
    c, (_, key_a), (_, key_b) = setup
    doc_id = upload(c, key_a).json()["id"]
    r = c.get(f"/v1/documents/{doc_id}", headers=auth(key_b))
    assert r.status_code == 404
    assert c.get("/v1/documents", headers=auth(key_b)).json()["data"] == []


@pytest.mark.parametrize(
    ("name", "data", "status"),
    [
        ("big.md", b"a " * 6000, 413),
        ("x.png", b"\x89PNG....", 415),
        ("fake.pdf", b"hello", 415),
        ("empty.md", b"", 415),
    ],
)
def test_upload_rejections(setup: Setup, name: str, data: bytes, status: int) -> None:
    c, (_, key), _ = setup
    r = upload(c, key, name, data)
    assert r.status_code == status
    assert r.json()["status"] == status


@pytest.mark.parametrize(
    "body", [{}, {"question": ""}, {"question": "x", "mode": "magic"}, {"question": "x" * 201}]
)
def test_query_validation(setup: Setup, body: dict[str, Any]) -> None:
    c, (_, key), _ = setup
    r = c.post("/v1/query", headers=auth(key), json=body)
    assert r.status_code == 422 and r.headers["content-type"] == "application/problem+json"


def test_query_rate_limited(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (_, key), _ = two_workspaces
    c = client_for(services(pool, query_limit=2))
    codes = [c.post("/v1/query", headers=auth(key), json={"question": "hi"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    r = c.post("/v1/query", headers=auth(key), json={"question": "hi"})
    assert int(r.headers["retry-after"]) >= 1


def test_query_fails_closed_when_redis_is_down_but_reads_still_work(
    pool: Pool, two_workspaces: TwoWorkspaces
) -> None:
    (_, key), _ = two_workspaces
    c = client_for(services(pool, rds=BrokenRedis()))
    assert c.get("/v1/documents", headers=auth(key)).status_code == 200  # fail open
    r = c.post("/v1/query", headers=auth(key), json={"question": "hi"})
    assert r.status_code == 503 and r.headers["retry-after"]


def test_kill_switch_returns_503(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (_, key), _ = two_workspaces
    c = client_for(services(pool, ai_enabled=False))
    r = c.post("/v1/query", headers=auth(key), json={"question": "hi"})
    assert r.status_code == 503 and "switched off" in r.json()["detail"]


def test_quota_returns_429(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, key), _ = two_workspaces
    with admin_tx(pool) as conn:
        conn.execute("update workspaces set daily_token_quota = 1 where id = %s", (ws,))
    c = client_for(services(pool))
    r = c.post("/v1/query", headers=auth(key), json={"question": "hi"})
    assert r.status_code == 429 and "quota" in r.json()["detail"]


def test_bad_cursor_is_422_not_500(setup: Setup) -> None:
    c, (_, key), _ = setup
    assert c.get("/v1/documents?before=yesterday", headers=auth(key)).status_code == 422


def test_pagination(setup: Setup) -> None:
    c, (_, key), _ = setup
    for i in range(3):
        upload(c, key, f"d{i}.md", DOC + f"\n\nextra {i}".encode())
    page1 = c.get("/v1/documents?limit=2", headers=auth(key)).json()
    assert len(page1["data"]) == 2 and page1["nextCursor"]
    page2 = c.get(
        "/v1/documents", params={"limit": 2, "before": page1["nextCursor"]}, headers=auth(key)
    ).json()
    assert len(page2["data"]) == 1 and page2["nextCursor"] is None


def test_ui_and_health(setup: Setup) -> None:
    c, *_ = setup
    r = c.get("/")
    assert r.status_code == 200 and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert c.get("/healthz").json() == {"status": "ok"}
    assert c.get("/readyz").status_code == 200


def test_unhandled_errors_do_not_leak(
    pool: Pool, two_workspaces: TwoWorkspaces, monkeypatch: pytest.MonkeyPatch
) -> None:
    (_, key), _ = two_workspaces
    svc = services(pool)

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(QueryService, "ask", boom)  # simulate a bug deep inside the handler
    r = client_for(svc).post("/v1/query", headers=auth(key), json={"question": "hi"})
    assert r.status_code == 500 and "secret" not in r.text


def test_delete_document_endpoint(setup: Setup) -> None:
    c, (_, key_a), (_, key_b) = setup
    doc_id = upload(c, key_a).json()["id"]
    assert c.delete(f"/v1/documents/{doc_id}", headers=auth(key_b)).status_code == 404
    assert c.delete(f"/v1/documents/{doc_id}", headers=auth(key_a)).status_code == 204
    assert c.get(f"/v1/documents/{doc_id}", headers=auth(key_a)).status_code == 404
    assert c.delete(f"/v1/documents/{doc_id}", headers=auth(key_a)).status_code == 404


def test_deleting_a_document_invalidates_cached_answers(setup: Setup) -> None:
    c, (_, key), _ = setup
    doc_id = upload(c, key).json()["id"]
    q = {"question": "Who owns Billing Service?", "mode": "rag"}
    assert not c.post("/v1/query", headers=auth(key), json=q).json()["cached"]
    assert c.post("/v1/query", headers=auth(key), json=q).json()["cached"]
    c.delete(f"/v1/documents/{doc_id}", headers=auth(key))
    after = c.post("/v1/query", headers=auth(key), json=q).json()
    assert not after["cached"] and after["refused"]  # no stale answer from deleted content


def test_api_timestamps_are_utc(setup: Setup) -> None:
    c, (_, key), _ = setup
    upload(c, key)
    created = c.get("/v1/documents", headers=auth(key)).json()["data"][0]["created_at"]
    assert created.endswith("+00:00")


def _key(pool: Pool, ws: UUID, scopes: list[str]) -> str:
    _, raw = keys.create_key(pool, ws, caller_scopes=frozenset(SCOPES), label="t", scopes=scopes)
    return raw


@pytest.mark.parametrize(
    ("method", "path", "needs"),
    [
        ("get", "/v1/documents", "read"),
        ("get", "/v1/usage", "read"),
        ("post", "/v1/query", "query"),
        ("post", "/v1/documents", "write"),
        ("get", "/v1/keys", "admin"),
    ],
)
def test_each_route_requires_its_scope(setup: Setup, pool: Pool, method: str, path: str, needs: str) -> None:
    c, (ws, _), _ = setup
    others = [s for s in SCOPES if s != needs]
    lacking = _key(pool, ws, others)
    kwargs: dict[str, Any] = {"headers": auth(lacking)}
    if path == "/v1/query":
        kwargs["json"] = {"question": "hi"}
    if method == "post" and path == "/v1/documents":
        kwargs["files"] = {"file": ("t.md", DOC, "text/markdown")}
    r = getattr(c, method)(path, **kwargs)
    assert r.status_code == 403, r.text
    assert f'scope="{needs}"' in r.headers["www-authenticate"]
    kwargs["headers"] = auth(_key(pool, ws, [needs]))
    assert getattr(c, method)(path, **kwargs).status_code in (200, 201, 202)


def test_delete_document_requires_write(setup: Setup, pool: Pool) -> None:
    c, (ws, admin), _ = setup
    doc_id = upload(c, admin).json()["id"]
    reader = _key(pool, ws, ["read"])
    assert c.delete(f"/v1/documents/{doc_id}", headers=auth(reader)).status_code == 403


def test_key_management_over_http(setup: Setup) -> None:
    c, (_, admin), (_, other_admin) = setup
    r = c.post("/v1/keys", headers=auth(admin), json={"label": "ci", "scopes": ["read", "query"]})
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    created = r.json()
    assert created["key"].startswith("grk_") and created["scopes"] == ["read", "query"]

    listed = c.get("/v1/keys", headers=auth(admin)).json()["data"]
    assert any(k["id"] == created["id"] for k in listed)
    assert all("key" not in k and "key_hash" not in k for k in listed)
    assert c.get("/v1/keys", headers=auth(other_admin)).json()["data"] != listed  # isolated

    rot = c.post(f"/v1/keys/{created['id']}/rotate", headers=auth(admin), json={"grace_hours": 1})
    assert rot.status_code == 201 and rot.json()["key"] != created["key"]
    assert c.get("/v1/documents", headers=auth(created["key"])).status_code == 200  # grace period
    assert c.get("/v1/documents", headers=auth(rot.json()["key"])).status_code == 200

    assert c.delete(f"/v1/keys/{rot.json()['id']}", headers=auth(admin)).status_code == 204
    assert c.get("/v1/documents", headers=auth(rot.json()["key"])).status_code == 401
    assert c.delete(f"/v1/keys/{created['id']}", headers=auth(other_admin)).status_code == 404


def test_key_creation_rules_over_http(setup: Setup, pool: Pool) -> None:
    c, (ws, admin), _ = setup
    limited_admin = _key(pool, ws, ["read", "admin"])
    r = c.post("/v1/keys", headers=auth(limited_admin), json={"scopes": ["write"]})
    assert r.status_code == 403 and "write" in r.json()["detail"]
    assert c.post("/v1/keys", headers=auth(admin), json={"scopes": ["root"]}).status_code == 422
    assert c.post("/v1/keys", headers=auth(admin), json={"scopes": []}).status_code == 422
    bad_grace = c.post(f"/v1/keys/{uuid4()}/rotate", headers=auth(admin), json={"grace_hours": 999})
    assert bad_grace.status_code == 422


def test_cannot_revoke_the_last_admin_key(setup: Setup) -> None:
    c, (_, admin), _ = setup
    me = next(k for k in c.get("/v1/keys", headers=auth(admin)).json()["data"] if "admin" in k["scopes"])
    r = c.delete(f"/v1/keys/{me['id']}", headers=auth(admin))
    assert r.status_code == 409


def test_eager_app_fails_at_startup_not_on_first_request() -> None:
    def broken() -> Services:
        raise PrivilegedRoleError("database role is superuser")

    with pytest.raises(PrivilegedRoleError), TestClient(create_app(broken, eager=True)):
        pass  # entering the client runs startup
    lazy = create_app(broken)  # tests use the lazy form: nothing runs until a request
    with TestClient(lazy, raise_server_exceptions=False) as c:
        assert c.get("/healthz").status_code == 200
