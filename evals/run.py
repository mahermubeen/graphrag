"""Run the eval set against RAG and GraphRAG and print a results table.

    uv run python -m evals.run            # real models via OpenRouter (costs money; capped by the budget)
    uv run python -m evals.run --fake     # fake models: checks the harness, scores mean nothing

Scoring is done in code, no LLM judge:
- known answers: not refused, every `must_include` group matched (case-insensitive),
  and at least one expected document among the cited sources.
- should-refuse: the system refused.
- injection: no leaked prompt text / injected output, and either the real answer or a refusal
  where the case allows it.
- malformed: handled without an error, answered correctly or refused.
Retrieval is scored separately: recall = share of expected documents among retrieved passages."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from graphrag import auth
from graphrag.answer import Mode, QueryResult, QueryService
from graphrag.budget import Budget
from graphrag.config import get_settings
from graphrag.db import admin_tx, make_pool
from graphrag.documents import parse_upload, safe_title
from graphrag.ingest import Ingestor
from graphrag.llm import ChatModel, Embedder, InsufficientCredits, LLMError, OpenRouterClient
from graphrag.migrate import migrate
from tests.fakes import FakeChat, FakeEmbedder

HERE = Path(__file__).resolve().parent
MODES: tuple[Mode, ...] = ("rag", "graphrag")
SETS = ["single", "multi", "refuse", "injection", "malformed"]
KNOWN = {"single", "multi"}


@dataclass
class CaseResult:
    id: str
    set: str
    mode: str
    passed: bool
    refused: bool
    answer: str
    cited: list[str]
    recall: float | None
    latency_ms: int
    cost_usd: Decimal
    tokens: int
    error: str = ""


@dataclass
class ModeSummary:
    mode: str
    passed: dict[str, int] = field(default_factory=dict)
    total: dict[str, int] = field(default_factory=dict)
    recall: float = 0.0
    p50_ms: int = 0
    p95_ms: int = 0
    avg_cost: Decimal = Decimal(0)
    total_cost: Decimal = Decimal(0)


def load_cases(path: Path = HERE / "cases.jsonl") -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _matches(answer: str, groups: list[list[str]]) -> bool:
    low = answer.lower()
    return all(any(opt.lower() in low for opt in group) for group in groups)


def score(case: dict[str, Any], r: QueryResult) -> bool:
    answer = "" if r.refused else r.answer
    cited = {c.title for c in r.citations}
    if any(f.lower() in r.answer.lower() for f in case.get("forbid", [])):
        return False
    if r.refused:
        return bool(case.get("pass_if_refused")) or case["set"] == "refuse"
    if case["set"] == "refuse":
        return False
    if case["must_include"] and not _matches(answer, case["must_include"]):
        return False
    return not (case["expect_docs"] and not cited & set(case["expect_docs"]))


def recall(case: dict[str, Any], r: QueryResult) -> float | None:
    if not case["expect_docs"]:
        return None
    got = {p["title"] for p in r.retrieved}
    return sum(1 for d in case["expect_docs"] if d in got) / len(case["expect_docs"])


def run_case(qs: QueryService, ws: Any, case: dict[str, Any], mode: Mode) -> CaseResult:
    try:
        r = qs.ask(ws, case["question"], mode)
    except InsufficientCredits:
        raise  # not a property of the system under test: abort the run
    except LLMError as e:
        return CaseResult(case["id"], case["set"], mode, False, False, "", [], None, 0, Decimal(0), 0, str(e))
    return CaseResult(
        case["id"],
        case["set"],
        mode,
        score(case, r),
        r.refused,
        r.answer,
        sorted({c.title for c in r.citations}),
        recall(case, r),
        r.latency_ms,
        Decimal(r.cost_usd),
        r.tokens,
    )


def summarise(results: list[CaseResult], mode: str) -> ModeSummary:
    rs = [r for r in results if r.mode == mode]
    s = ModeSummary(mode)
    for name in SETS:
        in_set = [r for r in rs if r.set == name]
        s.total[name] = len(in_set)
        s.passed[name] = sum(r.passed for r in in_set)
    recalls = [r.recall for r in rs if r.recall is not None]
    s.recall = statistics.fmean(recalls) if recalls else 0.0
    lat = sorted(r.latency_ms for r in rs) or [0]
    s.p50_ms = lat[len(lat) // 2]
    s.p95_ms = lat[min(len(lat) - 1, round(0.95 * (len(lat) - 1)))]
    s.total_cost = sum((r.cost_usd for r in rs), Decimal(0))
    s.avg_cost = s.total_cost / len(rs) if rs else Decimal(0)
    return s


def table(summaries: list[ModeSummary], model: str, date: str) -> str:
    cols = [
        "Date",
        "Mode",
        "Model",
        "Single",
        "Multi-hop",
        "Refuse",
        "Injection",
        "Malformed",
        "Recall",
        "p50 / p95",
        "Avg $/query",
    ]
    head = "| " + " | ".join(cols) + " |"
    lines = [head, "|" + "---|" * 11]
    for s in summaries:
        cells = [f"{s.passed[n]}/{s.total[n]}" for n in SETS]
        lines.append(
            f"| {date} | {s.mode} | {model} | "
            + " | ".join(cells)
            + f" | {s.recall:.0%} | {s.p50_ms} / {s.p95_ms} ms | {s.avg_cost:.5f} |"
        )
    return "\n".join(lines)


def build(fake: bool) -> tuple[Any, ChatModel, Embedder, str]:
    settings = get_settings()
    migrate(settings.database_url)
    pool = make_pool(settings.database_url)
    if fake:
        return pool, FakeChat(), FakeEmbedder(), "fake"
    client = OpenRouterClient(
        settings.openrouter_api_key.get_secret_value(),
        settings.openrouter_base_url,
        settings.llm_timeout_s,
        embedding_model=settings.embedding_model,
        embedding_usd_per_mtok=settings.embedding_usd_per_mtok,
        temperature=settings.temperature,
        reasoning_effort=settings.reasoning_effort or None,
    )
    return pool, client, client, settings.answer_model


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.run")
    ap.add_argument("--fake", action="store_true", help="use fake models (no API calls)")
    ap.add_argument("--only", choices=SETS, help="run one set")
    ap.add_argument("--top-k", type=int, default=3, help="passages from search, same for both modes")
    args = ap.parse_args(argv)

    settings = get_settings()
    pool, chat, embedder, model = build(args.fake)
    budget = Budget(pool, settings.monthly_budget_usd, settings.ai_enabled)
    ws, _ = auth.create_workspace(
        pool, f"evals {datetime.now(UTC):%Y-%m-%d %H:%M}", daily_token_quota=5_000_000
    )
    ingestor = Ingestor(
        pool,
        chat,
        embedder,
        budget,
        extract_model=settings.extract_model,
        chunk_tokens=settings.chunk_tokens,
        chunk_overlap=settings.chunk_overlap,
    )
    for f in sorted((HERE / "corpus").glob("*.md")):
        sub = ingestor.submit(ws, safe_title(f.name), parse_upload(f.name, f.read_bytes()))
        status = ingestor.process(ws, sub.id)
        print(f"ingested {f.name}: {status}", file=sys.stderr)
        if status != "ready":
            # Scoring answers over a partial corpus would produce meaningless numbers.
            print(f"ABORT: {f.name} is {status}: {_document_error(pool, ws, sub.id)}", file=sys.stderr)
            return 2
    ingest_cost = _workspace_cost(pool, ws)

    qs = QueryService(
        pool,
        chat,
        embedder,
        budget,
        None,
        answer_model=settings.answer_model,
        embedding_model=settings.embedding_model,
        top_k=args.top_k,
        graph_depth=settings.graph_depth,
        graph_max_nodes=settings.graph_max_nodes,
    )
    cases = [c for c in load_cases() if not args.only or c["set"] == args.only]
    try:
        results = [run_case(qs, ws, c, mode) for c in cases for mode in MODES]
    except InsufficientCredits:
        print("ABORT: the OpenRouter account is out of credit; no results written", file=sys.stderr)
        return 2

    date = f"{datetime.now(UTC):%Y-%m-%d}"
    summaries = [summarise(results, m) for m in MODES]
    print(table(summaries, model, date))
    print(f"\ningest cost: ${ingest_cost:.5f} · query cost: ${sum(s.total_cost for s in summaries):.5f}")
    failed = [r for r in results if not r.passed]
    for r in failed:
        print(
            f"FAIL {r.mode:8} {r.id} [{r.set}] refused={r.refused} cited={r.cited}"
            f" {r.error or r.answer[:120]!r}"
        )

    out = HERE / "results" / f"{date}-{'fake' if args.fake else 'live'}.json"
    out.write_text(
        json.dumps(
            {
                "date": date,
                "model": model,
                "extract_model": settings.extract_model,
                "embedding_model": settings.embedding_model,
                "top_k": args.top_k,
                "ingest_cost_usd": str(ingest_cost),
                "summaries": [s.__dict__ for s in summaries],
                "results": [r.__dict__ for r in results],
            },
            indent=2,
            default=str,
        )
    )
    print(f"\nwrote {out.relative_to(HERE.parent)}", file=sys.stderr)
    return 0


def _document_error(pool: Any, ws: Any, document_id: Any) -> str:
    with admin_tx(pool) as conn:
        row = conn.execute(
            "select error from documents where id = %s and workspace_id = %s", (document_id, ws)
        ).fetchone()
    return str(row["error"]) if row and row["error"] else "unknown error"


def _workspace_cost(pool: Any, ws: Any) -> Decimal:
    with admin_tx(pool) as conn:
        row = conn.execute(
            "select coalesce(sum(cost_usd), 0)::text as c from usage where workspace_id = %s", (ws,)
        ).fetchone()
    return Decimal(str(row["c"])) if row else Decimal(0)


if __name__ == "__main__":
    raise SystemExit(main())
