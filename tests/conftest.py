from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg_pool import ConnectionPool

from graphrag import auth
from graphrag.db import Conn, create_app_login, make_pool
from graphrag.migrate import migrate

ADMIN_URL = os.environ.get("TEST_DATABASE_URL", "")


def one(row: dict[str, object] | None) -> dict[str, object]:
    """The row a query that must return one row returned."""
    assert row is not None
    return row


TwoWorkspaces = tuple[tuple[UUID, str], tuple[UUID, str]]
Pool = ConnectionPool[Conn]


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    """A fresh database per test session, migrated, dropped afterwards."""
    if not ADMIN_URL:
        pytest.skip("TEST_DATABASE_URL not set (needs Postgres with pgvector)")
    name = f"graphrag_test_{secrets.token_hex(4)}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
    params = {k: str(v) for k, v in conninfo_to_dict(ADMIN_URL).items() if v is not None}
    params["dbname"] = name
    url = make_conninfo("", **params)
    migrate(url)
    yield url
    with psycopg.connect(ADMIN_URL, autocommit=True) as conn:
        conn.execute(sql.SQL("drop database if exists {} with (force)").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def pool(database_url: str) -> Iterator[ConnectionPool[Conn]]:
    p = make_pool(database_url, min_size=1, max_size=4)
    yield p
    p.close()


@pytest.fixture
def two_workspaces(pool: ConnectionPool[Conn]) -> TwoWorkspaces:
    a = auth.create_workspace(pool, f"A-{secrets.token_hex(3)}")
    b = auth.create_workspace(pool, f"B-{secrets.token_hex(3)}")
    return a, b


@pytest.fixture(scope="session")
def login_url(database_url: str) -> Iterator[str]:
    """A restricted login role (member of graphrag_app only), as created by
    `graphrag create-app-login`, and a URL that connects as it."""
    name = f"graphrag_test_login_{secrets.token_hex(3)}"
    password = secrets.token_urlsafe(24)
    create_app_login(database_url, name, password)
    params = {k: str(v) for k, v in conninfo_to_dict(database_url).items() if v is not None}
    params.update(user=name, password=password)
    yield make_conninfo("", **params)
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(sql.SQL("drop owned by {}").format(sql.Identifier(name)))
        conn.execute(sql.SQL("drop role {}").format(sql.Identifier(name)))


@pytest.fixture(scope="session")
def login_pool(login_url: str) -> Iterator[ConnectionPool[Conn]]:
    p = make_pool(login_url, min_size=1, max_size=4)
    yield p
    p.close()
