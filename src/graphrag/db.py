"""Database access. Every request-scoped query runs inside `tenant_tx`, which
switches to the graphrag_app role and sets the workspace for row level security,
so a query that forgets `WHERE workspace_id = ...` still can't see other tenants."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import psycopg
from pgvector.psycopg import register_vector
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
def system_tx(pool: ConnectionPool[Conn]) -> Iterator[Conn]:
    """A transaction as the owner role, bypassing RLS. Only for: API-key lookup
    (before the tenant is known), global spend totals, and admin CLI commands."""
    with pool.connection() as conn, conn.transaction():
        yield conn
