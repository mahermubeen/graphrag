"""The eval harness must not score runs the provider couldn't serve."""

from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

import pytest

from evals.run import load_cases, run_case
from graphrag.answer import QueryService
from graphrag.llm import InsufficientCredits, LLMError


class _Raises:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    def ask(self, *_: Any) -> Any:
        raise self.exc


def _stub(exc: Exception) -> QueryService:
    """A stand-in with QueryService's ask() that always raises."""
    return cast(QueryService, _Raises(exc))


CASE = {"id": "x", "set": "single", "question": "q", "must_include": [], "expect_docs": []}


def test_out_of_credit_aborts_instead_of_scoring() -> None:
    with pytest.raises(InsufficientCredits):
        run_case(_stub(InsufficientCredits("credit limit")), uuid4(), CASE, "rag")


def test_other_provider_errors_are_scored_as_failures() -> None:
    r = run_case(_stub(LLMError("HTTP 500")), uuid4(), CASE, "rag")
    assert not r.passed and r.error == "HTTP 500"


def test_case_file_is_well_formed() -> None:
    cases = load_cases()
    assert len(cases) == 35 and len({c["id"] for c in cases}) == 35
    assert {c["set"] for c in cases} == {"single", "multi", "refuse", "injection", "malformed"}
