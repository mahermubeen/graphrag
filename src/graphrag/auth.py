"""API keys: random, shown once, stored as SHA-256, revocable."""

from __future__ import annotations

import hashlib
import secrets
from uuid import UUID

from psycopg_pool import ConnectionPool

from graphrag.db import Conn, system_tx

PREFIX = "grk_"


def new_key() -> str:
    return PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


def resolve(pool: ConnectionPool[Conn], key: str) -> UUID | None:
    """Workspace for a key, or None. Runs as the owner because the tenant isn't
    known yet; it reads exactly one row by hash and nothing else."""
    if not key.startswith(PREFIX) or len(key) > 100:
        return None
    with system_tx(pool) as conn:
        row = conn.execute(
            "update api_keys set last_used_at = now()"
            " where key_hash = %s and revoked_at is null returning workspace_id",
            (hash_key(key),),
        ).fetchone()
    return UUID(str(row["workspace_id"])) if row else None


def create_workspace(
    pool: ConnectionPool[Conn], name: str, daily_token_quota: int = 200_000
) -> tuple[UUID, str]:
    """Admin operation: new workspace + its first API key (returned once)."""
    key = new_key()
    with system_tx(pool) as conn:
        row = conn.execute(
            "insert into workspaces (name, daily_token_quota) values (%s, %s) returning id",
            (name, daily_token_quota),
        ).fetchone()
        if row is None:
            raise RuntimeError("workspace insert returned no row")
        ws = UUID(str(row["id"]))
        conn.execute(
            "insert into api_keys (workspace_id, key_hash, label) values (%s, %s, 'default')",
            (ws, hash_key(key)),
        )
    return ws, key
