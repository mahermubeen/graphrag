"""Admin CLI: migrate, create a workspace (prints its API key once), ingest a
folder, run the background worker, serve the API."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from uuid import UUID

import uvicorn
from psycopg_pool import ConnectionPool

from graphrag import auth
from graphrag.config import get_settings
from graphrag.db import Conn, system_tx
from graphrag.documents import UnsupportedFile, parse_upload, safe_title
from graphrag.ingest import reclaim_stale
from graphrag.main import build_services
from graphrag.migrate import migrate


def pending_workspaces(pool: ConnectionPool[Conn]) -> list[UUID]:
    """Workspaces with pending documents. Runs as the owner (crosses tenants on
    purpose); the actual processing then runs per workspace under RLS."""
    with system_tx(pool) as conn:
        rows = conn.execute("select distinct workspace_id from documents where status = 'pending'").fetchall()
    return [UUID(str(r["workspace_id"])) for r in rows]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="graphrag")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="apply SQL migrations")
    cw = sub.add_parser("create-workspace", help="create a workspace and print its API key once")
    cw.add_argument("name")
    cw.add_argument("--daily-token-quota", type=int, default=200_000)
    ing = sub.add_parser("ingest", help="ingest every .md/.txt/.pdf file in a folder")
    ing.add_argument("workspace_id", type=UUID)
    ing.add_argument("folder", type=Path)
    wk = sub.add_parser("worker", help="process pending documents (all workspaces) in a loop")
    wk.add_argument("--once", action="store_true")
    sv = sub.add_parser("serve", help="run the API")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    args = p.parse_args(argv)

    settings = get_settings()
    if args.cmd == "migrate":
        applied = migrate(settings.database_url)
        print("applied:", ", ".join(applied) if applied else "nothing (up to date)")
        return 0
    if args.cmd == "serve":
        uvicorn.run("graphrag.main:app", host=args.host, port=args.port, proxy_headers=False)
        return 0

    s = build_services(settings)
    if args.cmd == "create-workspace":
        ws, key = auth.create_workspace(s.pool, args.name, args.daily_token_quota)
        print(f"workspace: {ws}\napi key (shown once, store it safely): {key}")
        return 0
    if args.cmd == "ingest":
        files = sorted(f for f in args.folder.iterdir() if f.suffix.lower() in (".md", ".txt", ".pdf"))
        for f in files:
            try:
                parsed = parse_upload(f.name, f.read_bytes())
            except UnsupportedFile as e:
                print(f"skip {f.name}: {e}", file=sys.stderr)
                continue
            sub_result = s.ingestor.submit(args.workspace_id, safe_title(f.name), parsed)
            status = (
                s.ingestor.process(args.workspace_id, sub_result.id)
                if sub_result.created
                else sub_result.status
            )
            print(f"{f.name}: {status}")
        return 0
    if args.cmd == "worker":
        while True:
            if reclaimed := reclaim_stale(s.pool):
                print(f"reclaimed {reclaimed} interrupted document(s)", flush=True)
            for ws in pending_workspaces(s.pool):
                for doc_id, status in s.ingestor.process_pending(ws):
                    print(f"{ws} {doc_id}: {status}", flush=True)
            if args.once:
                return 0
            time.sleep(2)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
