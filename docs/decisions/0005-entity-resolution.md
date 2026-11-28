# 0005: Deterministic entity resolution with aliases and a type-aware core-name rule

- Status: accepted
- Date: 2026-11-29

## Context
Documents name the same thing differently: "Team Harbor" in one, "Harbor" in another. With entities merged only by exact normalised name, they became two nodes and multi-hop questions ("who leads the team that runs Project Beacon?") lost the link between documents.

## Decision
Resolve each extracted entity, in order:
1. Its normalised name or a **validated model-suggested alias** already names an entity → reuse it. The extraction schema asks for aliases used in the passage. An alias is kept only if it shares core words with the name or equals its initials, so a sloppy alias can't merge unrelated nodes.
2. Its **core name** (generic words like "team", "service", "project", "inc" removed) matches an entity's name or core name **and the types are compatible** (equal, or one is generic) → reuse it. "Atlas" (team) = "Team Atlas" (team); "Billing" (team) ≠ "Billing Service" (service).
3. Otherwise create a new entity.

Aliases live in `entity_aliases (workspace_id, alias_norm, entity_id, source)` under RLS; the first entity to claim an alias keeps it. At query time, entities whose aliases match 1–4-word n-grams of the question also seed the graph walk. `graphrag merge-entities WORKSPACE` applies the core-name rule to data ingested earlier; `resolve.merge_entities` moves mentions, relations and aliases and drops relations that would become self-loops.

## Alternatives considered
- Embedding similarity between entity names: catches more variants, but needs an embedding per entity at ingest and a threshold that's hard to make safe ("Search Service" vs "Search Team" are close in vector space).
- An LLM pass to cluster entities: best recall, but a paid, non-deterministic step whose mistakes are hard to see.

## Consequences
- No extra model calls; merges are explainable (`source` column) and tested (`tests/test_resolve.py`, including an alias-only multi-hop case).
- Abbreviations that are neither initials nor confirmed by the model ("LDB" for "Ledger DB") still split; the eval set records this as a known failure mode.
- Two eval cases (m11, m12) depend on the merge, so a regression shows up as a score drop.
