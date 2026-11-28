"""Scoped, expiring, rotatable API keys."""

from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest

from graphrag import auth, keys
from graphrag.db import admin_tx, tenant_tx
from tests.conftest import Pool, TwoWorkspaces, one

ALL = frozenset(auth.SCOPES)


def test_create_list_and_resolve_a_scoped_key(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    info, raw = keys.create_key(pool, ws, caller_scopes=ALL, label="ci", scopes=["query", "read"])
    assert info.scopes == ["read", "query"]  # canonical order
    assert raw.startswith("grk_") and info.prefix == raw[:12]
    principal = auth.resolve(pool, raw)
    assert principal is not None and principal.scopes == {"read", "query"}
    listed = {k.id: k for k in keys.list_keys(pool, ws)}
    assert info.id in listed and not hasattr(listed[info.id], "key_hash")


def test_cannot_grant_scopes_you_do_not_have(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    with pytest.raises(keys.ScopeEscalationError, match="write"):
        keys.create_key(pool, ws, caller_scopes=frozenset({"read", "admin"}), label="x", scopes=["write"])


@pytest.mark.parametrize("scopes", [[], ["root"], ["read", "everything"]])
def test_rejects_unknown_or_empty_scopes(
    pool: Pool, two_workspaces: TwoWorkspaces, scopes: list[str]
) -> None:
    (ws, _), _ = two_workspaces
    with pytest.raises(keys.KeyPolicyError):
        keys.create_key(pool, ws, caller_scopes=ALL, label="x", scopes=scopes)


def test_expiring_key(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    info, raw = keys.create_key(pool, ws, caller_scopes=ALL, label="tmp", scopes=["read"], expires_in_days=1)
    assert info.expires_at is not None and auth.resolve(pool, raw) is not None
    with admin_tx(pool) as conn:
        conn.execute("update api_keys set expires_at = now() - interval '1 second' where id = %s", (info.id,))
    assert auth.resolve(pool, raw) is None
    with pytest.raises(keys.KeyPolicyError):
        keys.create_key(pool, ws, caller_scopes=ALL, label="x", scopes=["read"], expires_in_days=0)


def test_rotation_keeps_the_old_key_for_the_grace_period(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    old, old_raw = keys.create_key(pool, ws, caller_scopes=ALL, label="svc", scopes=["read", "query"])
    rotated = keys.rotate_key(pool, ws, old.id, grace_hours=24)
    assert rotated is not None
    new, new_raw = rotated
    assert new.label == "svc" and new.scopes == old.scopes and new_raw != old_raw
    assert auth.resolve(pool, old_raw) is not None  # still inside the grace period
    assert auth.resolve(pool, new_raw) is not None
    with admin_tx(pool) as conn:  # grace period over
        conn.execute("update api_keys set expires_at = now() - interval '1 second' where id = %s", (old.id,))
    assert auth.resolve(pool, old_raw) is None
    assert keys.rotate_key(pool, ws, old.id) is None  # can't rotate an expired key


def test_rotation_with_no_grace_cuts_over_immediately(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, _), _ = two_workspaces
    old, old_raw = keys.create_key(pool, ws, caller_scopes=ALL, label="svc", scopes=["read"])
    assert keys.rotate_key(pool, ws, old.id, grace_hours=0) is not None
    assert auth.resolve(pool, old_raw) is None
    with pytest.raises(keys.KeyPolicyError):
        keys.rotate_key(pool, ws, old.id, grace_hours=1000)


def test_revoke_and_last_admin_protection(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (ws, admin_raw), _ = two_workspaces
    admin = auth.resolve(pool, admin_raw)
    assert admin is not None
    assert keys.revoke_key(pool, ws, admin.key_id) == "last_admin"
    second, second_raw = keys.create_key(
        pool, ws, caller_scopes=ALL, label="admin2", scopes=list(auth.SCOPES)
    )
    assert keys.revoke_key(pool, ws, admin.key_id) == "revoked"
    assert auth.resolve(pool, admin_raw) is None
    assert keys.revoke_key(pool, ws, second.id) == "last_admin"
    assert keys.revoke_key(pool, ws, admin.key_id) == "not_found"  # already revoked
    reader, _ = keys.create_key(pool, ws, caller_scopes=ALL, label="r", scopes=["read"])
    assert keys.revoke_key(pool, ws, reader.id) == "revoked"
    assert auth.resolve(pool, second_raw) is not None


def test_keys_are_isolated_between_workspaces(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), (b, _) = two_workspaces
    info, raw = keys.create_key(pool, a, caller_scopes=ALL, label="a", scopes=["read"])
    assert info.id not in {k.id for k in keys.list_keys(pool, b)}
    assert keys.revoke_key(pool, b, info.id) == "not_found"
    assert keys.rotate_key(pool, b, info.id) is None
    assert keys.revoke_key(pool, a, uuid4()) == "not_found"
    assert auth.resolve(pool, raw) is not None  # untouched by B's attempts


def test_app_role_cannot_forge_a_key_for_another_workspace(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), (b, _) = two_workspaces
    with pytest.raises(psycopg.errors.InsufficientPrivilege), tenant_tx(pool, a) as conn:
        conn.execute(
            "insert into api_keys (workspace_id, key_hash, label, prefix, scopes)"
            " values (%s, 'x', 'evil', 'grk_', '{admin}')",
            (b,),
        )
    with tenant_tx(pool, a) as conn:
        n = one(conn.execute("select count(*) as n from api_keys where workspace_id = %s", (b,)).fetchone())
    assert n["n"] == 0
