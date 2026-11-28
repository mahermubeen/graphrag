"""The runtime as a restricted login role: everything the app needs works, and
nothing lets it bypass row level security."""

from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from graphrag import auth
from graphrag.budget import Budget
from graphrag.cli import pending_workspaces
from graphrag.db import PrivilegedRoleError, admin_tx, assert_restricted, create_app_login, tenant_tx
from graphrag.documents import parse_upload
from graphrag.ingest import Ingestor, reclaim_stale
from tests.conftest import Pool, TwoWorkspaces, one
from tests.fakes import FakeChat, FakeEmbedder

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
DOC = "# Teams\n\nTeam Atlas owns Billing Service.\n\nTeam Harbor owns Search Service."


def test_startup_check_refuses_the_owner_and_accepts_the_login(pool: Pool, login_pool: Pool) -> None:
    with pytest.raises(PrivilegedRoleError):
        assert_restricted(pool)
    assert_restricted(login_pool)


def test_login_role_cannot_escape_rls(login_pool: Pool, pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), _ = two_workspaces
    with admin_tx(pool) as conn:
        owner = str(one(conn.execute("select current_user as u").fetchone())["u"])
    with login_pool.connection() as conn, conn.transaction():
        conn.execute("reset role")  # back to the login role itself: still no rows
        for t in TABLES:
            q = sql.SQL("select count(*) as n from {}").format(sql.Identifier(t))
            assert one(conn.execute(q).fetchone())["n"] == 0, t
    with pytest.raises(psycopg.errors.InsufficientPrivilege), login_pool.connection() as conn:
        conn.execute(sql.SQL("set role {}").format(sql.Identifier(owner)))
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(login_pool, a) as conn:
        conn.execute("select key_hash from api_keys")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(login_pool, a) as conn:
        conn.execute("alter table documents disable row level security")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), login_pool.connection() as conn:
        conn.execute("create table sneaky (id int)")


def test_login_role_cannot_create_roles_or_grant_itself_more(login_pool: Pool) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege), login_pool.connection() as conn:
        conn.execute("create role sneaky login")


def test_runtime_paths_work_as_the_login_role(login_pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, key_a), (b, _) = two_workspaces
    principal = auth.resolve(login_pool, key_a)
    assert principal is not None and principal.workspace_id == a and principal.has("admin")
    assert auth.resolve(login_pool, "grk_" + "x" * 43) is None

    budget = Budget(login_pool, Decimal("1000"))
    assert budget.month_spend() >= 0
    chat, emb = FakeChat(), FakeEmbedder()
    ing = Ingestor(login_pool, chat, emb, budget, extract_model="x", chunk_tokens=100, chunk_overlap=10)
    sub = ing.submit(a, "teams.md", parse_upload("teams.md", DOC.encode()))
    assert a in pending_workspaces(login_pool)
    assert ing.process(a, sub.id) == "ready"
    with tenant_tx(login_pool, b) as conn:  # still isolated
        assert one(conn.execute("select count(*) as n from documents").fetchone())["n"] == 0
    assert reclaim_stale(login_pool) >= 0
    assert ing.delete(a, sub.id) == "deleted"


def test_create_app_login_is_idempotent_and_rejects_weak_passwords(database_url: str, login_url: str) -> None:
    user = str(conninfo_to_dict(login_url)["user"])
    create_app_login(database_url, user, "another-long-password-123")  # updates, doesn't fail
    with pytest.raises(ValueError, match="16 characters"):
        create_app_login(database_url, user, "short")
    create_app_login(database_url, user, str(conninfo_to_dict(login_url)["password"]))  # restore


def test_definer_functions_are_not_callable_by_public(pool: Pool) -> None:
    with admin_tx(pool) as conn:
        rows = conn.execute(
            "select p.proname, has_function_privilege('public', p.oid, 'execute') as public_exec,"
            " p.prosecdef from pg_proc p where p.proname in"
            " ('auth_resolve_key', 'global_month_spend',"
            "  'workspaces_with_pending', 'reclaim_stale_documents')"
        ).fetchall()
    assert len(rows) == 4
    assert all(r["prosecdef"] and not r["public_exec"] for r in rows)


def test_expired_and_revoked_keys_do_not_resolve(
    pool: Pool, login_pool: Pool, two_workspaces: TwoWorkspaces
) -> None:
    (_, key_a), _ = two_workspaces
    with admin_tx(pool) as conn:
        conn.execute(
            "update api_keys set expires_at = now() - interval '1 minute' where key_hash = %s",
            (auth.hash_key(key_a),),
        )
    assert auth.resolve(login_pool, key_a) is None
    with admin_tx(pool) as conn:
        conn.execute(
            "update api_keys set expires_at = null, revoked_at = now() where key_hash = %s",
            (auth.hash_key(key_a),),
        )
    assert auth.resolve(login_pool, key_a) is None
