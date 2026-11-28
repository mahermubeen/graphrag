"""API keys: random, shown once, stored as SHA-256, scoped, expiring, revocable.

Scopes: read (list documents, usage), write (upload, delete), query (the paid
route), admin (manage keys)."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from uuid import UUID

from psycopg_pool import ConnectionPool

from graphrag.db import Conn, admin_tx, runtime_tx

PREFIX = "grk_"
SCOPES: tuple[str, ...] = ("read", "write", "query", "admin")
DISPLAY_PREFIX_LEN = 12


@dataclass(frozen=True)
class Principal:
    workspace_id: UUID
    key_id: UUID
    scopes: frozenset[str]

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def new_key() -> str:
    return PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> bytes:
    return hashlib.sha256(key.encode()).digest()


def display_prefix(key: str) -> str:
    return key[:DISPLAY_PREFIX_LEN]


def resolve(pool: ConnectionPool[Conn], key: str) -> Principal | None:
    """The principal for a key, or None for unknown, revoked or expired keys.
    Runs as graphrag_app through auth_resolve_key (SECURITY DEFINER), which
    reads exactly one row by hash."""
    if not key.startswith(PREFIX) or len(key) > 100:
        return None
    with runtime_tx(pool) as conn:
        row = conn.execute(
            "select workspace_id, key_id, scopes from auth_resolve_key(%s)", (hash_key(key),)
        ).fetchone()
    if row is None:
        return None
    scopes = row["scopes"]
    return Principal(
        UUID(str(row["workspace_id"])),
        UUID(str(row["key_id"])),
        frozenset(str(s) for s in scopes) if isinstance(scopes, list) else frozenset(),
    )


def create_workspace(
    pool: ConnectionPool[Conn], name: str, daily_token_quota: int = 200_000
) -> tuple[UUID, str]:
    """Admin operation (admin URL): new workspace + an admin key (returned once)."""
    key = new_key()
    with admin_tx(pool) as conn:
        row = conn.execute(
            "insert into workspaces (name, daily_token_quota) values (%s, %s) returning id",
            (name, daily_token_quota),
        ).fetchone()
        if row is None:
            raise RuntimeError("workspace insert returned no row")
        ws = UUID(str(row["id"]))
        conn.execute(
            "insert into api_keys (workspace_id, key_hash, label, prefix, scopes)"
            " values (%s, %s, 'default', %s, %s)",
            (ws, hash_key(key), display_prefix(key), list(SCOPES)),
        )
    return ws, key
