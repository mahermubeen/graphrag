"""Entity-name normalisation used to merge mentions of the same thing."""

from __future__ import annotations

import re
import unicodedata

_PUNCT = re.compile(r"[^\w\s\-]", re.UNICODE)
_SPACE = re.compile(r"\s+")


def norm_name(name: str) -> str:
    s = unicodedata.normalize("NFKC", name).casefold()
    s = _PUNCT.sub(" ", s)
    s = _SPACE.sub(" ", s).strip(" -")
    if s.startswith("the "):
        s = s[4:]
    return s[:200]
