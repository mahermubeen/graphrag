"""Entity resolution: deciding that "Atlas", "Team Atlas" and "the Atlas team"
are one entity, without extra model calls.

For a newly extracted entity, in order:
1. Its normalised name or a validated alias already names an entity
   (alias source 'name' or 'llm') -> that entity.
2. Its core name (generic words like "team", "service", "project" removed)
   matches an entity's name or core name, and the types are compatible
   -> that entity. "Billing" (team) and "Billing Service" (service) stay apart.
3. Otherwise a new entity.

Aliases the model suggests are kept only if they plausibly name the same thing
(shared core words or initials), so a sloppy alias can't merge unrelated nodes."""

from __future__ import annotations

import re
from collections import defaultdict

from graphrag.db import Conn
from graphrag.extraction import Entity
from graphrag.normalize import norm_name, singular

GENERIC_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "team",
        "squad",
        "group",
        "department",
        "dept",
        "project",
        "program",
        "programme",
        "service",
        "services",
        "system",
        "inc",
        "ltd",
        "llc",
        "co",
        "company",
        "corp",
    }
)
GENERIC_TYPES = frozenset({"", "thing", "entity", "other", "unknown", "concept"})
MAX_ALIASES = 5
_WORD = re.compile(r"[\w-]+", re.UNICODE)


def core_name(norm: str) -> str:
    words = [w for w in norm.split() if w not in GENERIC_WORDS]
    return " ".join(words) or norm


def types_compatible(a: str, b: str) -> bool:
    a, b = singular(a), singular(b)  # also covers types stored before normalisation
    return a == b or a in GENERIC_TYPES or b in GENERIC_TYPES


def _initials(norm: str) -> str:
    """Initials of all words, generic ones included: "notification service" -> "ns"."""
    return "".join(w[0] for w in norm.split() if w)


def plausible_alias(name_norm: str, alias_norm: str) -> bool:
    """Does `alias` plausibly name the same thing as `name`?"""
    if not alias_norm or alias_norm == name_norm:
        return False
    name_core, alias_core = set(core_name(name_norm).split()), set(core_name(alias_norm).split())
    if name_core and alias_core and (alias_core <= name_core or name_core <= alias_core):
        return True
    compact = alias_norm.replace(" ", "").replace("-", "")
    return len(compact) >= 2 and compact == _initials(name_norm)


def valid_aliases(entity: Entity) -> list[str]:
    name = norm_name(entity.name)
    out: list[str] = []
    for raw in entity.aliases:
        a = norm_name(raw)
        if a not in out and plausible_alias(name, a):
            out.append(a)
        if len(out) >= MAX_ALIASES:
            break
    return out


def resolve_entity(conn: Conn, entity: Entity) -> int:
    """The entity ID for an extracted entity, creating it if needed, and record its aliases."""
    name = norm_name(entity.name)
    aliases = valid_aliases(entity)
    core = core_name(name)

    row = conn.execute(
        "select entity_id from entity_aliases"
        " where alias_norm = any(%s) and source in ('name', 'llm')"
        " order by array_position(%s, alias_norm) limit 1",
        ([name, *aliases], [name, *aliases]),
    ).fetchone()
    entity_id = int(str(row["entity_id"])) if row else None

    if entity_id is None:
        for cand in conn.execute(
            "select a.entity_id, e.type from entity_aliases a join entities e on e.id = a.entity_id"
            " where a.alias_norm = %s order by a.entity_id",
            (core,),
        ).fetchall():
            if types_compatible(str(cand["type"]), entity.type):
                entity_id = int(str(cand["entity_id"]))
                break

    if entity_id is None:
        created = conn.execute(
            "insert into entities (workspace_id, name, norm_name, type, description)"
            " values (app_workspace_id(), %s, %s, %s, %s)"
            " on conflict (workspace_id, norm_name) do update"
            "   set description = case when entities.description = '' then excluded.description"
            "                          else entities.description end"
            " returning id",
            (entity.name, name, entity.type, entity.description),
        ).fetchone()
        if created is None:
            raise RuntimeError("entity upsert returned no row")
        entity_id = int(str(created["id"]))
    elif entity.description:
        conn.execute(
            "update entities set description = %s where id = %s and description = ''",
            (entity.description, entity_id),
        )

    rows = [(name, "name"), *((a, "llm") for a in aliases)]
    if core != name:
        rows.append((core, "core"))
    for alias, source in rows:
        conn.execute(
            "insert into entity_aliases (workspace_id, alias_norm, entity_id, source)"
            " values (app_workspace_id(), %s, %s, %s) on conflict do nothing",
            (alias, entity_id, source),
        )
    return entity_id


def merge_entities(conn: Conn, keep: int, drop: int) -> None:
    """Fold entity `drop` into `keep`: mentions, relations and aliases move over,
    relations between the two disappear (they'd be self-loops), `drop` is deleted."""
    if keep == drop:
        return
    conn.execute(
        "insert into chunk_entities (chunk_id, entity_id, workspace_id)"
        " select chunk_id, %s, workspace_id from chunk_entities where entity_id = %s"
        " on conflict do nothing",
        (keep, drop),
    )
    conn.execute(
        "delete from relations where (src_id = %s and dst_id = %s) or (src_id = %s and dst_id = %s)",
        (drop, keep, keep, drop),
    )
    conn.execute(
        "insert into relations (workspace_id, src_id, dst_id, type, chunk_id)"
        " select workspace_id,"
        "   case when src_id = %(drop)s then %(keep)s else src_id end,"
        "   case when dst_id = %(drop)s then %(keep)s else dst_id end,"
        "   type, chunk_id"
        " from relations where src_id = %(drop)s or dst_id = %(drop)s"
        " on conflict do nothing",
        {"keep": keep, "drop": drop},
    )
    conn.execute("update entity_aliases set entity_id = %s where entity_id = %s", (keep, drop))
    conn.execute(
        "update entities k set description = d.description from entities d"
        " where k.id = %s and d.id = %s and k.description = ''",
        (keep, drop),
    )
    conn.execute("delete from entities where id = %s", (drop,))  # cascades its old rows


def merge_duplicates(conn: Conn) -> int:
    """Apply the core-name rule to entities already in the workspace (e.g.
    ingested before aliases existed). Returns how many entities were merged away."""
    rows = conn.execute("select id, norm_name, type from entities order by id").fetchall()
    groups: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for r in rows:
        groups[core_name(str(r["norm_name"]))].append((int(str(r["id"])), str(r["type"])))
    merged = 0
    for core, group in groups.items():
        members = group
        while members:
            keep_id, keep_type = members[0]
            rest = []
            for other_id, other_type in members[1:]:
                if types_compatible(keep_type, other_type):
                    merge_entities(conn, keep_id, other_id)
                    merged += 1
                else:
                    rest.append((other_id, other_type))
            conn.execute(
                "insert into entity_aliases (workspace_id, alias_norm, entity_id, source)"
                " values (app_workspace_id(), %s, %s, 'core') on conflict do nothing",
                (core, keep_id),
            )
            members = rest
    return merged


def question_aliases(question: str, max_words: int = 4) -> list[str]:
    """Normalised 1..max_words-word n-grams of the question, for alias lookup."""
    words = norm_name(question).split()
    grams = {" ".join(words[i : i + n]) for n in range(1, max_words + 1) for i in range(len(words) - n + 1)}
    return sorted(g for g in grams if len(g) >= 2)[:500]
