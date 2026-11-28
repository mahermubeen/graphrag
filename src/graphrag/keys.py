"""Managing a workspace's API keys. Everything runs under tenant_tx, so row
level security limits it to the caller's workspace, and the app role can't read
key hashes (column-level grants in migration 0003)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from psycopg_pool import ConnectionPool

from graphrag.auth import SCOPES, display_prefix, hash_key, new_key
from graphrag.db import Conn, tenant_tx

MAX_GRACE_HOURS = 168
MAX_EXPIRY_DAYS = 3650


@dataclass(frozen=True)
class KeyInfo:
    id: UUID
    label: str
    prefix: str
    scopes: list[str]
    created_at: datetime | None
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


class KeyPolicyError(ValueError):
    """The requested key change isn't valid (unknown scopes, bad expiry)."""


class ScopeEscalationError(KeyPolicyError):
    """A key tried to create a key with scopes it doesn't have."""


def _dt(value: object) -> datetime | None:
    return value if isinstance(value, datetime) else None


def _info(row: dict[str, object]) -> KeyInfo:
    scopes = row["scopes"]
    return KeyInfo(
        id=UUID(str(row["id"])),
        label=str(row["label"]),
        prefix=str(row["prefix"]),
        scopes=[str(s) for s in scopes] if isinstance(scopes, list) else [],
        created_at=_dt(row["created_at"]),
        last_used_at=_dt(row["last_used_at"]),
        expires_at=_dt(row["expires_at"]),
        revoked_at=_dt(row["revoked_at"]),
    )


def normalise_scopes(scopes: list[str]) -> list[str]:
    if not scopes or set(scopes) - set(SCOPES):
        raise KeyPolicyError(f"scopes must be a non-empty subset of: {', '.join(SCOPES)}")
    return [s for s in SCOPES if s in scopes]


def list_keys(pool: ConnectionPool[Conn], workspace_id: UUID) -> list[KeyInfo]:
    with tenant_tx(pool, workspace_id) as conn:
        rows = conn.execute(
            "select id, label, prefix, scopes, created_at, last_used_at, expires_at, revoked_at"
            " from api_keys order by created_at desc"
        ).fetchall()
    return [_info(r) for r in rows]


def _insert(conn: Conn, label: str, scopes: list[str], expires_in_days: int | None) -> tuple[KeyInfo, str]:
    raw = new_key()
    row = conn.execute(
        "insert into api_keys (workspace_id, key_hash, label, prefix, scopes, expires_at)"
        " values (app_workspace_id(), %s, %s, %s, %s,"
        "         case when %s::int is null then null else now() + make_interval(days => %s::int) end)"
        " returning id, label, prefix, scopes, created_at, last_used_at, expires_at, revoked_at",
        (hash_key(raw), label, display_prefix(raw), scopes, expires_in_days, expires_in_days),
    ).fetchone()
    if row is None:
        raise RuntimeError("key insert returned no row")
    return _info(row), raw


def create_key(
    pool: ConnectionPool[Conn],
    workspace_id: UUID,
    *,
    caller_scopes: frozenset[str],
    label: str,
    scopes: list[str],
    expires_in_days: int | None = None,
) -> tuple[KeyInfo, str]:
    """A new key, returned once. A key can't grant scopes it doesn't have."""
    wanted = normalise_scopes(scopes)
    if not set(wanted) <= caller_scopes:
        missing = ", ".join(sorted(set(wanted) - caller_scopes))
        raise ScopeEscalationError(f"a key can't grant scopes it doesn't have: {missing}")
    if expires_in_days is not None and not 1 <= expires_in_days <= MAX_EXPIRY_DAYS:
        raise KeyPolicyError(f"expires_in_days must be between 1 and {MAX_EXPIRY_DAYS}")
    with tenant_tx(pool, workspace_id) as conn:
        return _insert(conn, label, wanted, expires_in_days)


def rotate_key(
    pool: ConnectionPool[Conn], workspace_id: UUID, key_id: UUID, grace_hours: int = 24
) -> tuple[KeyInfo, str] | None:
    """Issue a replacement with the same label and scopes; the old key keeps
    working for `grace_hours` so clients can switch without downtime.
    None if there's no active key with that ID in this workspace."""
    if not 0 <= grace_hours <= MAX_GRACE_HOURS:
        raise KeyPolicyError(f"grace_hours must be between 0 and {MAX_GRACE_HOURS}")
    with tenant_tx(pool, workspace_id) as conn:
        old = conn.execute(
            "select id, label, prefix, scopes, created_at, last_used_at, expires_at, revoked_at"
            " from api_keys where id = %s and revoked_at is null"
            " and (expires_at is null or expires_at > now()) for update",
            (key_id,),
        ).fetchone()
        if old is None:
            return None
        info = _info(old)
        new = _insert(conn, info.label, info.scopes, None)
        conn.execute(
            "update api_keys set expires_at = least(coalesce(expires_at, 'infinity'),"
            " now() + make_interval(hours => %s)) where id = %s",
            (grace_hours, key_id),
        )
        return new


def revoke_key(
    pool: ConnectionPool[Conn], workspace_id: UUID, key_id: UUID
) -> Literal["revoked", "not_found", "last_admin"]:
    """Revoke now. Refuses to revoke the workspace's last active admin key, which
    would leave nobody able to manage keys (use the CLI to recover)."""
    with tenant_tx(pool, workspace_id) as conn:
        row = conn.execute(
            "select id, label, prefix, scopes, created_at, last_used_at, expires_at, revoked_at"
            " from api_keys where id = %s and revoked_at is null for update",
            (key_id,),
        ).fetchone()
        if row is None:
            return "not_found"
        if "admin" in _info(row).scopes:
            others = conn.execute(
                "select count(*) as n from api_keys where id <> %s and 'admin' = any(scopes)"
                " and revoked_at is null and (expires_at is null or expires_at > now())",
                (key_id,),
            ).fetchone()
            if others is None or int(str(others["n"])) == 0:
                return "last_admin"
        conn.execute("update api_keys set revoked_at = now() where id = %s", (key_id,))
    return "revoked"
