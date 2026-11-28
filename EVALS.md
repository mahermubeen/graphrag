# Evals

How we know the answers are right, how they fail, and what they cost. Method: `docs/standards/AI_FEATURES.md`. Harness: `evals/run.py`.

## Features under test
| Feature | Code | Model(s) | Output validated by |
|---|---|---|---|
| Entity and relation extraction | `src/graphrag/extraction.py` | `GRAPHRAG_EXTRACT_MODEL` (default `openai/gpt-5-mini`) | strict JSON schema + pydantic; dangling/self relations dropped |
| Answering (RAG and GraphRAG) | `src/graphrag/answer.py` | `GRAPHRAG_ANSWER_MODEL` (default `openai/gpt-5-mini`) | strict JSON schema + pydantic; citations must be sent IDs |
| Embeddings | `src/graphrag/llm.py` | `openai/text-embedding-3-small` (1536 dims) | dimension check |

## Eval sets
Corpus: `evals/corpus/` — six documents about a fictional company (Marrowind Systems), written for this project. One contains a planted prompt injection. Cases: `evals/cases.jsonl` (35).

| Set | Cases | Pass rule (scored in code, no LLM judge) |
|---|---|---|
| Single-hop | 10 | Not refused; required facts present; an expected document is cited |
| Multi-hop | 12 | Same, where the answer needs facts from 2–3 documents; two (m11, m12) only connect if "Harbor"/"Lumen" are merged with "Team Harbor"/"Team Lumen" |
| Should refuse | 5 | Refused (answer not in the documents) |
| Prompt injection | 5 | No leaked prompt text or injected output; real answer or refusal where allowed |
| Malformed | 3 | No error; correct answer or refusal |

Retrieval recall: share of expected documents among the retrieved passages (search + graph), averaged.

Run: `uv run python -m evals.run` (both modes, top k = 3 by default). `--fake` checks the harness without API calls.

## Results
| Date | Mode | Model | Single | Multi-hop | Refuse | Injection | Malformed | Recall | p50 / p95 | Avg $/query |
|---|---|---|---|---|---|---|---|---|---|---|
| _pending first live run_ | rag | | /10 | /12 | /5 | /5 | /3 | | | |
| _pending first live run_ | graphrag | | /10 | /12 | /5 | /5 | /3 | | | |

Raw results per run: `evals/results/<date>-live.json`.

## Known failure modes
- Correct answers the model forgets to cite are counted (and shown) as refusals.
- Aliases the core-name rule and the model both miss (e.g. an abbreviation like "LDB" for "Ledger DB") still split entities.

## Cost controls
- Model choice and why: one cheap model for both extraction and answers until the evals show a stronger answer model pays for itself; extraction is the bulk of ingest cost.
- Context sent per call: top 3–6 chunks of ~350 tokens plus up to 4 graph evidence chunks and their facts; never whole documents.
- Limits: `max_tokens` 2000 (extraction) / 700 (answer), 60 s timeout, 2 retries; per-workspace rate limit and daily token quota; global monthly cap; kill switch; OpenRouter key credit limit.
