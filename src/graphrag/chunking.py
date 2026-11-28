"""Split text into overlapping chunks of roughly `max_tokens` tokens.

Tokens are approximated as words x 4/3 (close enough for English with common
embedding tokenizers, and it keeps us free of a tokenizer dependency). Chunks
follow paragraph boundaries where possible and carry the nearest markdown
heading, so a chunk from the middle of a section still says what it's about."""

from __future__ import annotations

import re
from dataclasses import dataclass

_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")
_BREAK = "\u2029"  # paragraph-break marker between words; becomes a blank line


@dataclass(frozen=True)
class Chunk:
    ord: int
    text: str
    token_count: int


def estimate_tokens(text: str) -> int:
    return max(1, round(len(text.split()) * 4 / 3))


def _paragraphs(text: str) -> list[tuple[str, list[str]]]:
    """(nearest heading, words) for each paragraph."""
    out: list[tuple[str, list[str]]] = []
    heading = ""
    for raw in re.split(r"\n\s*\n", text):
        block = raw.strip()
        if not block:
            continue
        m = _HEADING.match(block.splitlines()[0])
        if m:
            heading = m.group(1).strip()
        out.append((heading, block.split()))
    return out


def _words(tokens: list[str]) -> int:
    return sum(1 for t in tokens if t != _BREAK)


def _pieces(words: list[str], max_words: int, room: int) -> list[list[str]]:
    """Split a paragraph. One that must be split anyway first fills the room left
    in the current chunk, so a heading never ends up alone in a chunk."""
    if len(words) <= max_words or room < 1:
        return [words[i : i + max_words] for i in range(0, len(words), max_words)]
    rest = words[room:]
    return [words[:room]] + [rest[i : i + max_words] for i in range(0, len(rest), max_words)]


def _pack(
    paragraphs: list[tuple[str, list[str]]], max_words: int, overlap_words: int
) -> list[tuple[str, list[str]]]:
    """Greedily pack paragraphs into chunks; a new section always starts a new chunk."""
    chunks: list[tuple[str, list[str]]] = []
    current: list[str] = []
    current_heading = ""
    for heading, words in paragraphs:
        if current and heading != current_heading:
            chunks.append((current_heading, current))  # no overlap across sections
            current = []
        for i, part in enumerate(_pieces(words, max_words, max_words - _words(current))):
            piece = [_BREAK, *part] if i == 0 and current else part
            if current and _words(current) + _words(piece) > max_words:
                chunks.append((current_heading, current))
                tail = current[-overlap_words:] if overlap_words else []
                current = tail if _words(tail) + _words(piece) <= max_words else []
            if not current:
                current_heading = heading
            current = current + piece if current else [w for w in piece if w != _BREAK]
    if current:
        chunks.append((current_heading, current))
    return chunks


def chunk_text(text: str, max_tokens: int = 350, overlap_tokens: int = 50) -> list[Chunk]:
    if max_tokens < 10 or not 0 <= overlap_tokens < max_tokens:
        raise ValueError("need max_tokens >= 10 and 0 <= overlap_tokens < max_tokens")
    max_words = max(1, max_tokens * 3 // 4)
    out: list[Chunk] = []
    for i, (heading, words) in enumerate(_pack(_paragraphs(text), max_words, overlap_tokens * 3 // 4)):
        body = " ".join(words).replace(f" {_BREAK} ", "\n\n").replace(_BREAK, "").strip()
        if heading and not body.lstrip("# ").startswith(heading):
            body = f"[{heading}] {body}"
        out.append(Chunk(ord=i, text=body, token_count=estimate_tokens(body)))
    return out
