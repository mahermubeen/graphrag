"""Deterministic stand-ins for the LLM and embedding model."""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from graphrag.config import EMBEDDING_DIM
from graphrag.llm import LLMError, Usage

WORD = re.compile(r"[a-z0-9][a-z0-9\-]+")


class FakeEmbedder:
    """Hashed bag of words: texts sharing words get similar vectors."""

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        self.calls += 1
        out = []
        for t in texts:
            v = [0.0] * EMBEDDING_DIM
            for w in WORD.findall(t.lower()):
                h = int.from_bytes(hashlib.sha256(w.encode()).digest()[:4], "big")
                v[h % EMBEDDING_DIM] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        tokens = sum(len(t.split()) for t in texts)
        return out, Usage("fake-embed", tokens, 0, Decimal("0.000001") * tokens)


# "X owns Y", "X affected Y" ... between capitalised names or IDs
REL = re.compile(
    r"((?:[A-Z][\w\-]*)(?: [A-Z][\w\-]*)*) (owns|affected|leads|depends on|runs on|runs|replaces) "
    r"((?:[A-Z][\w\-]*)(?: [A-Z][\w\-]*)*)"
)


def rule_extractor(passage: str) -> dict[str, Any]:
    entities: dict[str, dict[str, Any]] = {}
    relations = []
    for src, rel, dst in REL.findall(passage):
        for name in (src, dst):
            entities.setdefault(name, {"name": name, "type": "thing", "description": "", "aliases": []})
        relations.append({"source": src, "type": rel, "target": dst})
    return {"entities": list(entities.values()), "relations": relations}


class FakeChat:
    """knowledge_graph -> rule_extractor; answer -> `answer_fn(user_prompt)`."""

    def __init__(self, answer_fn: Callable[[str], dict[str, Any]] | None = None) -> None:
        self.answer_fn = answer_fn or cite_first
        self.calls: list[str] = []
        self.fail: Exception | None = None

    def chat_json(
        self, *, model: str, system: str, user: str, schema_name: str, schema: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        self.calls.append(schema_name)
        if self.fail:
            raise self.fail
        if schema_name == "knowledge_graph":
            passage = user.split("<passage>\n", 1)[1].rsplit("\n</passage>", 1)[0]
            raw = rule_extractor(passage)
        elif schema_name == "answer":
            raw = self.answer_fn(user)
        else:
            raise LLMError(f"unexpected schema {schema_name}")
        return raw, Usage(model, len(user.split()), 20, Decimal("0.0001"))


SOURCE_ID = re.compile(r'<source id="(c\d+)"')


def cite_first(user: str) -> dict[str, Any]:
    ids = SOURCE_ID.findall(user)
    return {"answer": f"see {ids[0]}", "citations": ids[:1], "confidence": "medium"}


def source_ids(user: str) -> list[str]:
    return SOURCE_ID.findall(user)
