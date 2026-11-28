"""Row level security, tested through the same tenant_tx the app uses."""

from __future__ import annotations

from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import ConnectionPool

from graphrag.db import Conn, tenant_tx
from tests.conftest import TwoWorkspaces, one

TABLES = [
    "workspaces",
    "api_keys",
    "documents",
    "chunks",
    "entities",
    "relations",
    "chunk_entities",
    "usage",
    "entity_aliases",
]


def _seed(pool: ConnectionPool[Conn], ws: UUID, tag: str) -> UUID:
    with tenant_tx(pool, ws) as conn:
        row = conn.execute(
            "insert into documents (workspace_id, title, content_hash, mime)"
            " values (app_workspace_id(), %s, %s, 'text/plain') returning id",
            (f"doc {tag}", tag.encode()),
        ).fetchone()
        assert row
        doc = UUID(str(row["id"]))
        c = conn.execute(
            "insert into chunks (workspace_id, document_id, ord, content, token_count)"
            " values (app_workspace_id(), %s, 0, %s, 3) returning id",
            (doc, f"secret of {tag}"),
        ).fetchone()
        e1 = conn.execute(
            "insert into entities (workspace_id, name, norm_name, type)"
            " values (app_workspace_id(), 'X', 'x', 't')"
            " returning id"
        ).fetchone()
        e2 = conn.execute(
            "insert into entities (workspace_id, name, norm_name, type)"
            " values (app_workspace_id(), 'Y', 'y', 't')"
            " returning id"
        ).fetchone()
        assert c and e1 and e2
        conn.execute(
            "insert into relations (workspace_id, src_id, dst_id, type, chunk_id)"
            " values (app_workspace_id(), %s, %s, 'r', %s)",
            (e1["id"], e2["id"], c["id"]),
        )
        conn.execute(
            "insert into chunk_entities (chunk_id, entity_id, workspace_id)"
            " values (%s, %s, app_workspace_id())",
            (c["id"], e1["id"]),
        )
        conn.execute(
            "insert into usage (workspace_id, kind, model) values (app_workspace_id(), 'embed', 'm')"
        )
        conn.execute(
            "insert into entity_aliases (workspace_id, alias_norm, entity_id, source)"
            " values (app_workspace_id(), %s, %s, 'name')",
            (f"alias {tag}", e1["id"]),
        )
    return doc


def test_each_workspace_sees_only_its_rows(pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces) -> None:
    (a, _), (b, _) = two_workspaces
    _seed(pool, a, "a")
    _seed(pool, b, "b")
    for ws, other in ((a, b), (b, a)):
        with tenant_tx(pool, ws) as conn:
            for t in TABLES:
                col = "id" if t == "workspaces" else "workspace_id"
                q = sql.SQL("select distinct {} as w from {}").format(sql.Identifier(col), sql.Identifier(t))
                rows = conn.execute(q).fetchall()
                assert {UUID(str(r["w"])) for r in rows} == {ws}, t
            assert not conn.execute(
                "select 1 from chunks where content like %s", ("%of " + ("b" if other == b else "a"),)
            ).fetchone()


def test_no_workspace_set_means_no_rows(pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces) -> None:
    (a, _), _ = two_workspaces
    _seed(pool, a, "unset")
    with pool.connection() as conn, conn.transaction():
        conn.execute("set local role graphrag_app")
        for t in TABLES:
            q = sql.SQL("select count(*) as n from {}").format(sql.Identifier(t))
            assert one(conn.execute(q).fetchone())["n"] == 0, t


def test_cannot_write_rows_for_another_workspace(
    pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces
) -> None:
    (a, _), (b, _) = two_workspaces
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(pool, a) as conn:
        conn.execute(
            "insert into documents (workspace_id, title, content_hash, mime)"
            " values (%s, 't', 'h', 'text/plain')",
            (b,),
        )


def test_cannot_move_a_row_to_another_workspace(
    pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces
) -> None:
    (a, _), (b, _) = two_workspaces
    doc = _seed(pool, a, "move")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(pool, a) as conn:
        conn.execute("update documents set workspace_id = %s where id = %s", (b, doc))


def test_cannot_update_or_delete_other_workspace_rows(
    pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces
) -> None:
    (a, _), (b, _) = two_workspaces
    doc_b = _seed(pool, b, "victim")
    with tenant_tx(pool, a) as conn:
        assert conn.execute("update documents set title = 'pwned' where id = %s", (doc_b,)).rowcount == 0
        assert conn.execute("delete from documents where id = %s", (doc_b,)).rowcount == 0
    with tenant_tx(pool, b) as conn:
        row = conn.execute("select title from documents where id = %s", (doc_b,)).fetchone()
        assert row and row["title"] == "doc victim"


def test_app_role_cannot_read_api_keys_of_others_or_change_quota_elsewhere(
    pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces
) -> None:
    (a, _), (b, _) = two_workspaces
    with tenant_tx(pool, a) as conn:
        assert (
            one(conn.execute("select count(*) as n from api_keys where workspace_id = %s", (b,)).fetchone())[
                "n"
            ]
            == 0
        )
        assert conn.execute("update workspaces set daily_token_quota = 1 where id = %s", (b,)).rowcount == 0


def test_app_role_cannot_bypass_rls_or_alter_schema(
    pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces
) -> None:
    (a, _), _ = two_workspaces
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(pool, a) as conn:
        conn.execute("alter table documents disable row level security")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(pool, a) as conn:
        conn.execute("delete from usage")  # insert/select only on usage


def test_forged_workspace_setting_is_just_another_tenant(
    pool: ConnectionPool[Conn], two_workspaces: TwoWorkspaces
) -> None:
    """Even if code set app.workspace_id from user input, it only selects a tenant
    (here a non-existent one): no cross-tenant union, no error leak."""
    with tenant_tx(pool, uuid4()) as conn:
        assert one(conn.execute("select count(*) as n from documents").fetchone())["n"] == 0
