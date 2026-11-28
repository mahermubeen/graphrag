"""Database access. Every request-scoped query runs inside `tenant_tx`, which
switches to the graphrag_app role and sets the workspace for row level security,
so a query that forgets `WHERE workspace_id = ...` still can't see other tenants."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

Conn = psycopg.Connection[dict[str, object]]


def _configure(conn: psycopg.Connection[object]) -> None:
    register_vector(conn)


def make_pool(url: str, min_size: int = 1, max_size: int = 10) -> ConnectionPool[Conn]:
    pool: ConnectionPool[Conn] = ConnectionPool(
        url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"row_factory": dict_row, "options": "-c statement_timeout=15000 -c TimeZone=UTC"},
        configure=_configure,
        open=True,
    )
    return pool


@contextmanager
def tenant_tx(pool: ConnectionPool[Conn], workspace_id: UUID) -> Iterator[Conn]:
    """A transaction restricted to one workspace by RLS."""
    with pool.connection() as conn, conn.transaction():
        conn.execute("set local role graphrag_app")
        conn.execute("select set_config('app.workspace_id', %s, true)", (str(workspace_id),))
        yield conn


@contextmanager
def runtime_tx(pool: ConnectionPool[Conn]) -> Iterator[Conn]:
    """A transaction as graphrag_app with no workspace set: sees no rows of any
    table. Used to call the SECURITY DEFINER functions from migration 0003, the
    only runtime operations that cross workspaces."""
    with pool.connection() as conn, conn.transaction():
        conn.execute("set local role graphrag_app")
        yield conn


@contextmanager
def admin_tx(pool: ConnectionPool[Conn]) -> Iterator[Conn]:
    """A transaction as whatever role the pool connects with (the owner, for the
    admin URL), bypassing RLS. Only for the admin CLI, the eval harness and
    tests; never on a request path."""
    with pool.connection() as conn, conn.transaction():
        yield conn


class PrivilegedRoleError(RuntimeError):
    """The runtime database role could bypass row level security."""


def assert_restricted(pool: ConnectionPool[Conn]) -> None:
    """Refuse to run as a role that could bypass RLS: superuser, BYPASSRLS, or
    the owner of any table in the schema (owners skip RLS unless FORCEd)."""
    with pool.connection() as conn:
        row = conn.execute(
            "select r.rolname, r.rolsuper, r.rolbypassrls,"
            " exists (select 1 from pg_tables t where t.schemaname = 'public'"
            "         and t.tableowner = current_user) as owns_tables"
            " from pg_roles r where r.rolname = current_user"
        ).fetchone()
    if row is None:
        raise PrivilegedRoleError("cannot read the current database role")
    if row["rolsuper"] or row["rolbypassrls"] or row["owns_tables"]:
        raise PrivilegedRoleError(
            f"database role {row['rolname']!s} is superuser, has BYPASSRLS or owns tables; "
            "connect as a restricted login (graphrag create-app-login) or unset "
            "GRAPHRAG_REQUIRE_RESTRICTED_ROLE"
        )


def create_app_login(admin_url: str, name: str, password: str) -> None:
    """Create (or update the password of) a login role whose only privileges
    come from membership in graphrag_app. Run with the admin URL."""
    if not password or len(password) < 16:
        raise ValueError("the app database password must be at least 16 characters")
    with psycopg.connect(admin_url, autocommit=True) as conn:
        exists = conn.execute("select 1 from pg_roles where rolname = %s", (name,)).fetchone()
        verb = sql.SQL("alter role") if exists else sql.SQL("create role")
        conn.execute(
            sql.SQL("{} {} login nosuperuser nocreatedb nocreaterole nobypassrls password {}").format(
                verb, sql.Identifier(name), sql.Literal(password)
            )
        )
        conn.execute(
            sql.SQL("grant graphrag_app to {} with inherit true, set true").format(sql.Identifier(name))
        )
        conn.execute(
            sql.SQL("grant connect on database {} to {}").format(
                sql.Identifier(conn.info.dbname), sql.Identifier(name)
            )
        )
