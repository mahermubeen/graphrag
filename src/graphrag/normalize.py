"""Entity-name normalisation used to merge mentions of the same thing."""

from __future__ import annotations

import re
import unicodedata

_PUNCT = re.compile(r"[^\w\s\-]", re.UNICODE)
_SPACE = re.compile(r"\s+")


def singular(word: str) -> str:
    """Crude singular for one-word entity types ("teams" -> "team", "services" ->
    "service", "databases" -> "database"); leaves "status", "analysis", "access"."""
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def norm_name(name: str) -> str:
    s = unicodedata.normalize("NFKC", name).casefold()
    s = _PUNCT.sub(" ", s)
    s = _SPACE.sub(" ", s).strip(" -")
    if s.startswith("the "):
        s = s[4:]
    return s[:200]
