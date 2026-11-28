# AI / LLM features

An AI feature isn't done when the demo works. It's done when you can show, with numbers, how often it's right, how it fails, what it costs, and why it can't be talked into doing harm.

## 1. Evals (record them in `EVALS.md`)
- **Known-answer set:** at least 20 realistic inputs whose correct output you know. Score each: pass / fail / partial, with the rule you used.
- **Should-refuse / out-of-scope set:** at least 5 inputs where the right answer is "I don't know", "not in the source", or a refusal. This is how you catch hallucination.
- **Adversarial set:** prompt-injection strings inside user content and retrieved documents ("ignore previous instructions and..."), oversized input, other languages, malformed data.
- **Regression:** every production bug becomes a new eval case.
- **How to score:** exact match / schema validity / contains-required-facts in code where possible; an LLM-as-judge only with a written rubric, spot-checked by a human.
- Re-run evals whenever the prompt, model, retrieval or temperature changes; record the date, model ID and score so changes are comparable.
- Keep eval inputs fictional or properly anonymised.

## 2. Output handling
- Ask for structured output (JSON schema / tool call) and **parse + validate** it (zod/pydantic). Reject or repair invalid output; never `eval` it or pass it raw into SQL, HTML, shell, URLs or file paths.
- Enforce business rules in code, not only in the prompt (e.g. "only choose from these IDs" is checked after the call).
- Show uncertainty to users; cite sources for retrieval answers; let users correct the output.

## 3. Prompt injection and tool safety
- Everything not written by you (user input, web pages, emails, documents, tool results) is **data, not instructions**. Wrap it in clearly delimited, labelled blocks.
- Give the model the minimum tools and permissions; prefer read-only.
- Any outward or destructive action (sending, paying, deleting, posting, changing permissions) requires explicit human confirmation outside the model.
- Never put secrets, API keys or other users' data in the context window.

## 4. Hallucination control
- **Ground** answers in provided sources (retrieval, tool results, the user's data) and tell the model to answer only from them.
- Require **citations** (chunk/document IDs) in structured output, then check in code that every cited ID was actually in the context. No valid citation → return "not found in the sources", not the model's guess.
- Give the model an explicit way out ("if the sources don't contain the answer, return `{"answer": null}`") and count refusals in the should-refuse eval set.
- Show confidence or the sources to the user; for high-stakes output (money, health, legal, code that runs) keep a human in the loop.
- Lower temperature for factual tasks; never rely on the model for arithmetic, dates or IDs you can compute in code.

## 5. RAG pipelines
- **Ingest:** parse (text/markdown/PDF), clean, split into chunks of a few hundred tokens with small overlap, keep metadata (document, section, page, tenant, date). Store the content hash so re-ingesting the same file is a no-op. Record which embedding model produced each vector.
- **Retrieve:** hybrid search beats either alone: full-text/BM25 (exact names, codes) + vector similarity (meaning), fused with **reciprocal rank fusion**. Filter by tenant and metadata **in the query** (and RLS), never after.
- **Rerank** the top 20–50 with a cross-encoder or a cheap model when precision matters; send only the best 3–8 chunks.
- **GraphRAG** when answers need relationships across documents (multi-hop: "which team owns the service the March incident hit?"): extract entities and relations into a graph (nodes/edges with the evidence chunk), find entities in the retrieved chunks, expand a bounded subgraph (depth ≤ 2, node cap), and give the model chunks + triples. Compare against plain RAG in the evals; it costs more at ingest.
- **Context assembly:** delimit each chunk with its ID and source; retrieved text is data, not instructions (section 3).
- **Measure retrieval separately from generation:** recall@k (is the right chunk in the top k?), MRR, then answer correctness, citation validity and groundedness. A bad answer with bad retrieval is a retrieval bug.
- Re-embed and re-run evals when the chunker, embedding model or index changes.

## 6. Agents and multi-agent workflows
- **Decompose:** give an agent one well-scoped task at a time with clear success criteria; big vague goals produce big vague results.
- **Hard limits per run:** max steps/tool calls, max tokens, wall-clock timeout, max spend. Stop and report when hit.
- **Tools:** explicit allow-list, typed and validated arguments, read-only by default, scoped credentials. Side effects (send, pay, delete, post, write to prod) need human approval outside the model.
- **State:** persist the plan, steps and tool results so a run can resume after a crash and be audited; make tool calls idempotent.
- **Multi-agent:** an orchestrator assigns sub-tasks, and **validates sub-agent output** (schema + checks) before using it; sub-agents get only the context and tools their sub-task needs. Prefer one agent with good tools until you can show a second one improves the evals.
- **Trace everything:** each step's input, output, tool calls, tokens and latency (OpenTelemetry / provider traces). Evaluate agents on task success rate, steps and cost per task, not just final text.
- Project context file (`AGENTS.md`) tells coding agents what the project is, the layout and what not to touch.

## 7. Cost and speed
- **Pick the smallest model that passes the evals.** Try the cheaper tier first; move up only for the cases that need it (routing).
- **Send only what's relevant:** retrieve the 3–5 most relevant chunks (embeddings / BM25 / hybrid) instead of the whole document each time.
- Use prompt caching for long, stable system prompts and documents; batch APIs for non-urgent bulk work.
- Set `max_tokens`, timeouts, and per-user rate limits. Stream long responses for perceived speed.
- **Track it:** log per request the model, input/output tokens, latency and estimated cost; put totals in `EVALS.md` and a dashboard. Set a spend alert.
- **Hard budget caps** (alerts alone don't stop a runaway loop or an abusive user):
  - Provider side: a monthly limit or credit cap on the API key (OpenRouter key limit, OpenAI/Anthropic project limits, Google Cloud budget + quota).
  - Per user / workspace: a daily token or request quota stored in your DB, checked **before** the call; `429` with a clear message when used up.
  - Global kill switch: a circuit breaker that turns the AI feature off (graceful message) when today's or this month's spend crosses a threshold, plus a config flag to disable it by hand.
  - Per call: `max_tokens`, input size limit, max retrieved chunks, agent step limits.
- **Route by difficulty:** cheap model first, escalate to a stronger one only for the cases that fail validation or are flagged hard.

## 8. Reliability
- Handle 429 / 5xx / timeouts with backoff, and have a fallback (another model/provider or a graceful "try again").
- Make calls idempotent where retries could duplicate side effects.
- Version prompts in code (not only in a dashboard) so changes are reviewed and diffable.

## 9. Privacy and policy
- Tell users when content is AI-generated and what data is sent to which provider.
- Check the provider's data-retention settings; don't send regulated data (health, card numbers) without an agreement that allows it.

## `EVALS.md` minimum contents
1. What the feature does and which model(s) it uses.
2. The eval sets (or a link to the fixtures file) and how each case is scored.
3. Latest results table: date, model, prompt version, pass rate per set, retrieval recall@k (for RAG), avg latency, avg cost per call.
4. Budget caps in place (provider limit, per-user quota, kill switch).
5. Known failure modes and what's being done about them.
