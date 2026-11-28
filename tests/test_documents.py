import pytest

from graphrag.documents import UnsupportedFile, parse_upload, safe_title


def test_markdown_and_text() -> None:
    assert parse_upload("notes.md", b"# Hi\r\n\r\n\r\n\r\nthere").mime == "text/markdown"
    p = parse_upload("notes.txt", "café".encode())
    assert p.mime == "text/plain" and p.text == "café"


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("empty.txt", b""),
        ("fake.pdf", b"just text"),
        ("image.png", b"\x89PNG\r\n"),
        ("binary.txt", b"abc\x00def"),
        ("latin1.txt", "café".encode("latin-1")),
        ("pdf-named-txt.txt", b"%PDF-1.7 ..."),
        ("broken.pdf", b"%PDF-1.7 not really"),
    ],
)
def test_rejects_bad_files(name: str, data: bytes) -> None:
    with pytest.raises(UnsupportedFile):
        parse_upload(name, data)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\report.pdf", "report.pdf"),
        ("<script>alert(1)</script>.md", "script.md"),  # "/" splits the path; "<>" dropped
        ("<b>notes.md", "bnotes.md"),
        ("", "Untitled"),
        (None, "Untitled"),
        ("...", "Untitled"),
    ],
)
def test_safe_title(raw: str | None, want: str) -> None:
    assert safe_title(raw) == want
