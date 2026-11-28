"""Turning uploads into text: type checked by content, not just the filename."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass

from pypdf import PdfReader
from pypdf.errors import PdfReadError

MAX_PDF_PAGES = 200


class UnsupportedFile(ValueError):
    """The upload isn't a supported, well-formed text, markdown or PDF file."""


@dataclass(frozen=True)
class ParsedFile:
    mime: str
    text: str


_SAFE_TITLE = re.compile(r"[^\w .,()\-]+", re.UNICODE)


def safe_title(filename: str | None, fallback: str = "Untitled") -> str:
    """A display title from an untrusted filename: no path parts, no odd characters."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _SAFE_TITLE.sub("", name).strip(" .")
    return (name or fallback)[:300]


def parse_upload(filename: str | None, data: bytes) -> ParsedFile:
    if not data:
        raise UnsupportedFile("file is empty")
    ext = (filename or "").lower().rsplit(".", 1)[-1] if "." in (filename or "") else ""
    if data.startswith(b"%PDF-"):
        if ext not in ("pdf", ""):
            raise UnsupportedFile("file content is PDF but the name says otherwise")
        return ParsedFile("application/pdf", _pdf_text(data))
    if ext == "pdf":
        raise UnsupportedFile("file is named .pdf but isn't a PDF")
    if ext not in ("txt", "md", "markdown", ""):
        raise UnsupportedFile("only .txt, .md and .pdf files are supported")
    if b"\x00" in data:
        raise UnsupportedFile("binary files aren't supported")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise UnsupportedFile("text files must be UTF-8") from e
    mime = "text/markdown" if ext in ("md", "markdown") else "text/plain"
    return ParsedFile(mime, _clean(text))


def _pdf_text(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise UnsupportedFile(f"PDFs are limited to {MAX_PDF_PAGES} pages")
        text = "\n\n".join(page.extract_text() or "" for page in reader.pages)
    except (PdfReadError, ValueError, KeyError) as e:
        if isinstance(e, UnsupportedFile):
            raise
        raise UnsupportedFile("couldn't read this PDF") from e
    text = _clean(text)
    if not text.strip():
        raise UnsupportedFile("no extractable text in this PDF (scanned images aren't supported)")
    return text


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()
