"""Entity resolution: aliases, the core-name rule, merging."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

import pytest

from graphrag.answer import QueryService
from graphrag.budget import Budget
from graphrag.db import Conn, tenant_tx
from graphrag.documents import parse_upload
from graphrag.extraction import Entity, parse_extraction
from graphrag.ingest import Ingestor
from graphrag.resolve import (
    core_name,
    merge_duplicates,
    merge_entities,
    plausible_alias,
    question_aliases,
    resolve_entity,
    types_compatible,
    valid_aliases,
)
from tests.conftest import Pool, TwoWorkspaces, one
from tests.fakes import FakeChat, FakeEmbedder


# ------------------------------------------------------------------ pure rules
@pytest.mark.parametrize(
    ("norm", "core"),
    [
        ("team atlas", "atlas"),
        ("the billing service", "billing"),
        ("project beacon", "beacon"),
        ("team", "team"),
        ("inc-2026-031", "inc-2026-031"),
    ],
)
def test_core_name(norm: str, core: str) -> None:
    assert core_name(norm) == core


def test_types_compatible() -> None:
    assert types_compatible("team", "team")
    assert types_compatible("team", "thing")
    assert not types_compatible("team", "service")


@pytest.mark.parametrize(
    ("name", "alias", "ok"),
    [
        ("team atlas", "atlas", True),
        ("ledger db", "ldb", False),  # initials of the core words are "ld"
        ("notification service", "ns", True),
        ("team atlas", "billing", False),  # unrelated: a sloppy alias can't merge nodes
        ("team atlas", "team atlas", False),  # same as the name: nothing to add
    ],
)
def test_plausible_alias(name: str, alias: str, ok: bool) -> None:
    assert plausible_alias(name, alias) is ok


def test_valid_aliases_filters_and_caps() -> None:
    e = Entity(name="Team Atlas", type="team", aliases=["Atlas", "atlas", "Billing", "the Atlas team", "TA"])
    assert valid_aliases(e) == ["atlas", "atlas team", "ta"]


def test_relations_may_use_an_alias() -> None:
    raw = {
        "entities": [
            {"name": "Team Harbor", "type": "team", "description": "", "aliases": ["Harbor"]},
            {"name": "Project Beacon", "type": "project", "description": "", "aliases": []},
        ],
        "relations": [{"source": "Harbor", "type": "runs", "target": "Project Beacon"}],
    }
    out = parse_extraction(raw)
    assert [(r.source, r.target) for r in out.relations] == [("Team Harbor", "Project Beacon")]


def test_question_aliases() -> None:
    grams = question_aliases("Who leads Atlas?")
    assert {"atlas", "leads atlas", "who leads atlas"} <= set(grams)


# ------------------------------------------------------------- with a database
def _names(conn: Conn) -> list[str]:
    return [str(r["name"]) for r in conn.execute("select name from entities order by id").fetchall()]


def test_core_name_merges_same_type_in_either_order(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), (b, _) = two_workspaces
    with tenant_tx(pool, a) as conn:
        first = resolve_entity(conn, Entity(name="Team Atlas", type="team"))
        assert resolve_entity(conn, Entity(name="Atlas", type="team")) == first
        assert resolve_entity(conn, Entity(name="the Atlas team", type="thing")) == first
        assert _names(conn) == ["Team Atlas"]
    with tenant_tx(pool, b) as conn:
        first = resolve_entity(conn, Entity(name="Atlas", type="team"))
        assert resolve_entity(conn, Entity(name="Team Atlas", type="team")) == first


def test_no_merge_across_incompatible_types(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), _ = two_workspaces
    with tenant_tx(pool, a) as conn:
        team = resolve_entity(conn, Entity(name="Billing", type="team"))
        service = resolve_entity(conn, Entity(name="Billing Service", type="service"))
        assert team != service


def test_llm_alias_merges(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), _ = two_workspaces
    with tenant_tx(pool, a) as conn:
        ns = resolve_entity(conn, Entity(name="Notification Service", type="service", aliases=["NS"]))
        assert resolve_entity(conn, Entity(name="NS", type="system")) == ns


def test_merge_entities_moves_everything_and_drops_self_loops(
    pool: Pool, two_workspaces: TwoWorkspaces
) -> None:
    (a, _), _ = two_workspaces
    ing = Ingestor(pool, FakeChat(), FakeEmbedder(), Budget(pool, Decimal(1000)), extract_model="x")
    sub = ing.submit(
        a, "t.md", parse_upload("t.md", b"Team Atlas owns Billing Service. Atlas owns Invoice API.")
    )
    with tenant_tx(pool, a) as conn:
        chunk = one(conn.execute("select id from chunks where document_id = %s", (sub.id,)).fetchone())["id"]
        ids = {}
        for name in ("Team Atlas", "Atlas", "Billing Service", "Invoice API"):
            ids[name] = int(
                str(
                    one(
                        conn.execute(
                            "insert into entities (workspace_id, name, norm_name, type)"
                            " values (app_workspace_id(), %s, lower(%s), 'thing') returning id",
                            (name, name),
                        ).fetchone()
                    )["id"]
                )
            )
        for src, dst in (
            ("Team Atlas", "Billing Service"),
            ("Atlas", "Invoice API"),
            ("Atlas", "Team Atlas"),
        ):
            conn.execute(
                "insert into relations (workspace_id, src_id, dst_id, type, chunk_id)"
                " values (app_workspace_id(), %s, %s, 'owns', %s)",
                (ids[src], ids[dst], chunk),
            )
        conn.execute(
            "insert into chunk_entities (chunk_id, entity_id, workspace_id)"
            " values (%s, %s, app_workspace_id())",
            (chunk, ids["Atlas"]),
        )
        merge_entities(conn, ids["Team Atlas"], ids["Atlas"])
        rels = conn.execute("select src_id, dst_id from relations order by dst_id").fetchall()
        mentions = conn.execute("select entity_id from chunk_entities").fetchall()
    assert {(r["src_id"], r["dst_id"]) for r in rels} == {
        (ids["Team Atlas"], ids["Billing Service"]),
        (ids["Team Atlas"], ids["Invoice API"]),
    }
    assert {m["entity_id"] for m in mentions} == {ids["Team Atlas"]}


def test_merge_duplicates_fixes_legacy_data(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), _ = two_workspaces
    with tenant_tx(pool, a) as conn:
        for name, typ in (
            ("Team Harbor", "team"),
            ("Harbor", "team"),
            ("Billing", "team"),
            ("Billing Service", "service"),
        ):
            conn.execute(
                "insert into entities (workspace_id, name, norm_name, type)"
                " values (app_workspace_id(), %s, lower(%s), %s)",
                (name, name, typ),
            )
        assert merge_duplicates(conn) == 1
        assert sorted(_names(conn)) == ["Billing", "Billing Service", "Team Harbor"]
        assert merge_duplicates(conn) == 0  # idempotent


def test_aliases_are_isolated_between_workspaces(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    (a, _), (b, _) = two_workspaces
    with tenant_tx(pool, a) as conn:
        resolve_entity(conn, Entity(name="Team Lumen", type="team"))
    with tenant_tx(pool, b) as conn:
        assert one(conn.execute("select count(*) as n from entity_aliases").fetchone())["n"] == 0
        fresh = resolve_entity(conn, Entity(name="Lumen", type="team"))  # B's own entity
        assert _names(conn) == ["Lumen"] and fresh > 0


# --------------------------------------------------------------- end to end
TEAMS = "# Teams\n\nTomas Ekberg leads Team Harbor. Team Harbor owns Search Service."
PROJECTS = "# Projects\n\nHarbor runs Project Beacon. Project Beacon moves Search Service to Vega."


def _who_leads_beacon(user: str) -> dict[str, Any]:
    blocks = dict(re.findall(r'<source id="(c\d+)"[^>]*>\n(.*?)\n</source>', user, re.S))
    lead = next((k for k, v in blocks.items() if "Tomas Ekberg leads Team Harbor" in v), None)
    runs = next((k for k, v in blocks.items() if "Harbor runs Project Beacon" in v), None)
    if lead and runs:
        return {"answer": "Tomas Ekberg.", "citations": [runs, lead], "confidence": "high"}
    return {"answer": None, "citations": [], "confidence": "low"}


def test_short_name_in_one_document_joins_the_graph(pool: Pool, two_workspaces: TwoWorkspaces) -> None:
    """projects.md says "Harbor", teams.md says "Team Harbor": only merging them
    connects "Project Beacon" to its team lead."""
    (ws, _), _ = two_workspaces
    chat, emb, budget = FakeChat(_who_leads_beacon), FakeEmbedder(), Budget(pool, Decimal(1000))
    ing = Ingestor(pool, chat, emb, budget, extract_model="x", chunk_tokens=100, chunk_overlap=10)
    for name, text in (("teams.md", TEAMS), ("projects.md", PROJECTS)):
        sub = ing.submit(ws, name, parse_upload(name, text.encode()))
        assert ing.process(ws, sub.id) == "ready"
    with tenant_tx(pool, ws) as conn:
        assert "Harbor" not in _names(conn)  # merged into Team Harbor
    qs = QueryService(pool, chat, emb, budget, None, answer_model="a", embedding_model="e", top_k=1)
    r = qs.ask(ws, "Who leads the team that runs Project Beacon?", "graphrag")
    assert not r.refused and "Tomas Ekberg" in r.answer
    assert {c.title for c in r.citations} == {"teams.md", "projects.md"}


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("Teams", "team"),
        ("services", "service"),
        ("Databases", "database"),
        ("companies", "company"),
        ("status", "status"),
        ("analysis", "analysis"),
        ("access", "access"),
        ("team", "team"),
    ],
)
def test_entity_types_are_singular(raw: str, want: str) -> None:
    assert Entity(name="x", type=raw).type == want
