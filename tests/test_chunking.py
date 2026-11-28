import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from graphrag.chunking import chunk_text

words = st.text(alphabet="abcdefghij", min_size=1, max_size=8)
paragraph = st.lists(words, min_size=1, max_size=120).map(" ".join)
document = st.lists(paragraph, min_size=1, max_size=12).map("\n\n".join)


@given(document, st.integers(20, 400), st.integers(0, 15))
@settings(max_examples=150, deadline=None)
def test_every_word_kept_and_chunks_bounded(text: str, max_tokens: int, overlap: int) -> None:
    chunks = chunk_text(text, max_tokens, overlap)
    max_words = max(1, max_tokens * 3 // 4)
    joined = " ".join(c.text for c in chunks).split()
    for w in text.split():
        assert w in joined
    for c in chunks:
        assert 0 < len(c.text.split()) <= max_words
    assert [c.ord for c in chunks] == list(range(len(chunks)))


def test_sections_never_share_a_chunk() -> None:
    text = "# Teams\n\nTeam Atlas owns Billing Service.\n\n# Incidents\n\nINC-1 affected Billing Service."
    chunks = chunk_text(text, 200, 20)
    assert len(chunks) == 2
    assert "Incidents" not in chunks[0].text
    assert chunks[1].text.startswith("# Incidents")


def test_heading_prefixed_on_continuation_chunks() -> None:
    text = "# Policies\n\n" + " ".join(["word"] * 300)
    chunks = chunk_text(text, 100, 10)
    assert all(c.text.startswith(("# Policies", "[Policies]")) for c in chunks)


def test_empty_text_gives_no_chunks() -> None:
    assert chunk_text("   \n\n  ") == []


def test_rejects_bad_parameters() -> None:
    with pytest.raises(ValueError):
        chunk_text("x", 100, 100)
