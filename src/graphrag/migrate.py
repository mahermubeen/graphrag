"""Forward-only SQL migrations shipped inside the package
(src/graphrag/migrations), each in its own transaction, serialised with an
advisory lock so two instances can't migrate at once.

They're read with importlib.resources so they're found wherever the package is
installed (source checkout, wheel, Docker image)."""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable

import psycopg


def migration_files() -> list[Traversable]:
    folder = resources.files("graphrag").joinpath("migrations")
    return sorted((f for f in folder.iterdir() if f.name.endswith(".sql")), key=lambda f: f.name)


_LOCK_ID = 727_001


def migrate(url: str) -> list[str]:
    applied: list[str] = []
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("select pg_advisory_lock(%s)", (_LOCK_ID,))
        try:
            conn.execute(
                "create table if not exists schema_migrations ("
                " version text primary key, applied_at timestamptz not null default now())"
            )
            done = {r[0] for r in conn.execute("select version from schema_migrations").fetchall()}
            files = migration_files()
            if not files:
                raise RuntimeError("no migration files found in the graphrag package")
            for f in files:
                version = f.name.removesuffix(".sql")
                if version in done:
                    continue
                with conn.transaction():
                    conn.execute(f.read_text(encoding="utf-8").encode())
                    conn.execute("insert into schema_migrations (version) values (%s)", (version,))
                applied.append(version)
        finally:
            conn.execute("select pg_advisory_unlock(%s)", (_LOCK_ID,))
    return applied
