"""CLI. Admin commands (migrate, create-app-login, create-workspace, create-key,
merge-entities) use GRAPHRAG_ADMIN_DATABASE_URL; ingest, worker and serve use
the runtime GRAPHRAG_DATABASE_URL."""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

import uvicorn
from psycopg_pool import ConnectionPool

from graphrag import auth
from graphrag.config import Settings, get_settings
from graphrag.db import Conn, create_app_login, make_pool, runtime_tx, tenant_tx
from graphrag.documents import UnsupportedFile, parse_upload, safe_title
from graphrag.ingest import reclaim_stale
from graphrag.keys import create_key
from graphrag.main import build_services
from graphrag.migrate import migrate
from graphrag.resolve import merge_duplicates


def pending_workspaces(pool: ConnectionPool[Conn]) -> list[UUID]:
    """Workspaces with pending documents, via the workspaces_with_pending
    SECURITY DEFINER function; processing then runs per workspace under RLS."""
    with runtime_tx(pool) as conn:
        rows = conn.execute("select workspaces_with_pending() as w").fetchall()
    return [UUID(str(r["w"])) for r in rows]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="graphrag")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="apply SQL migrations (admin URL)")
    al = sub.add_parser(
        "create-app-login",
        help="create/update the restricted runtime login role (password from GRAPHRAG_APP_DB_PASSWORD)",
    )
    al.add_argument("name", nargs="?", default="graphrag_api")
    cw = sub.add_parser("create-workspace", help="create a workspace and print its admin API key once")
    cw.add_argument("name")
    cw.add_argument("--daily-token-quota", type=int, default=200_000)
    ck = sub.add_parser("create-key", help="create an API key for a workspace (admin recovery)")
    ck.add_argument("workspace_id", type=UUID)
    ck.add_argument("--scopes", default="read,query", help="comma-separated: read,write,query,admin")
    ck.add_argument("--label", default="cli")
    ck.add_argument("--expires-in-days", type=int)
    me = sub.add_parser("merge-entities", help="merge duplicate entities (e.g. 'Atlas' and 'Team Atlas')")
    me.add_argument("workspace_id", type=UUID)
    ing = sub.add_parser("ingest", help="ingest every .md/.txt/.pdf file in a folder")
    ing.add_argument("workspace_id", type=UUID)
    ing.add_argument("folder", type=Path)
    wk = sub.add_parser("worker", help="process pending documents (all workspaces) in a loop")
    wk.add_argument("--once", action="store_true")
    sv = sub.add_parser("serve", help="run the API")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    return p


def _admin_pool(settings: Settings) -> ConnectionPool[Conn]:
    return make_pool(settings.admin_url, min_size=1, max_size=2)


def cmd_migrate(args: argparse.Namespace, settings: Settings) -> int:
    applied = migrate(settings.admin_url)
    print("applied:", ", ".join(applied) if applied else "nothing (up to date)")
    return 0


def cmd_create_app_login(args: argparse.Namespace, settings: Settings) -> int:
    create_app_login(settings.admin_url, args.name, os.environ.get("GRAPHRAG_APP_DB_PASSWORD", ""))
    print(f"login role {args.name} ready (member of graphrag_app only)")
    return 0


def cmd_create_workspace(args: argparse.Namespace, settings: Settings) -> int:
    pool = _admin_pool(settings)
    try:
        ws, key = auth.create_workspace(pool, args.name, args.daily_token_quota)
    finally:
        pool.close()
    print(f"workspace: {ws}\napi key (admin scope, shown once, store it safely): {key}")
    return 0


def cmd_create_key(args: argparse.Namespace, settings: Settings) -> int:
    pool = _admin_pool(settings)
    try:
        info, raw = create_key(
            pool,
            args.workspace_id,
            caller_scopes=frozenset(auth.SCOPES),
            label=args.label,
            scopes=[x.strip() for x in args.scopes.split(",") if x.strip()],
            expires_in_days=args.expires_in_days,
        )
    finally:
        pool.close()
    print(f"key {info.id} scopes={','.join(info.scopes)} (shown once, store it safely): {raw}")
    return 0


def cmd_merge_entities(args: argparse.Namespace, settings: Settings) -> int:
    pool = _admin_pool(settings)
    try:
        with tenant_tx(pool, args.workspace_id) as conn:
            merged = merge_duplicates(conn)
    finally:
        pool.close()
    print(f"merged {merged} duplicate entit{'y' if merged == 1 else 'ies'}")
    return 0


def cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    s = build_services(settings)
    files = sorted(f for f in args.folder.iterdir() if f.suffix.lower() in (".md", ".txt", ".pdf"))
    for f in files:
        try:
            parsed = parse_upload(f.name, f.read_bytes())
        except UnsupportedFile as e:
            print(f"skip {f.name}: {e}", file=sys.stderr)
            continue
        sub = s.ingestor.submit(args.workspace_id, safe_title(f.name), parsed)
        status = s.ingestor.process(args.workspace_id, sub.id) if sub.created else sub.status
        print(f"{f.name}: {status}")
    return 0


def cmd_worker(args: argparse.Namespace, settings: Settings) -> int:
    s = build_services(settings)
    while True:
        if reclaimed := reclaim_stale(s.pool):
            print(f"reclaimed {reclaimed} interrupted document(s)", flush=True)
        for ws in pending_workspaces(s.pool):
            for doc_id, status in s.ingestor.process_pending(ws):
                print(f"{ws} {doc_id}: {status}", flush=True)
        if args.once:
            return 0
        time.sleep(2)


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    uvicorn.run("graphrag.main:app", host=args.host, port=args.port, proxy_headers=False)
    return 0


COMMANDS: dict[str, Callable[[argparse.Namespace, Settings], int]] = {
    "migrate": cmd_migrate,
    "create-app-login": cmd_create_app_login,
    "create-workspace": cmd_create_workspace,
    "create-key": cmd_create_key,
    "merge-entities": cmd_merge_entities,
    "ingest": cmd_ingest,
    "worker": cmd_worker,
    "serve": cmd_serve,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return COMMANDS[args.cmd](args, get_settings())


if __name__ == "__main__":
    raise SystemExit(main())
