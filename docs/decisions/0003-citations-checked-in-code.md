# 0003: Citations are validated in code; no valid citation means no answer

- Status: accepted
- Date: 2026-11-28

## Context
LLMs answer confidently from their own knowledge, invent sources, and can be steered by text inside documents.

## Decision
- The model sees only retrieved passages, each in a `<source id="cN">` block, plus graph facts tagged with the source they came from (and only from sources it can see).
- It must return JSON `{answer, citations, confidence}` (strict JSON schema, `provider.require_parameters` so only providers that enforce it are used), parsed with pydantic.
- In code, every citation must be an ID we sent; unknown IDs are dropped. An answer left with no valid citation is replaced with "I couldn't find that in your documents."

## Consequences
- Hallucinated sources can't reach the user; refusals are measurable (should-refuse eval set).
- A correct answer the model forgot to cite is shown as a refusal: we prefer that failure mode.
- Citations prove the source was provided, not that it supports the claim; groundedness is checked by the eval set.
