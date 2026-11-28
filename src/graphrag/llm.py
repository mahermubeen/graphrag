"""OpenRouter client: structured JSON chat completions and embeddings.

Server-side only. Every call has a timeout, retries transient failures (408,
429, 502, 503, network errors) with backoff and honours Retry-After, and
returns token usage + cost so callers can enforce budgets."""

from __future__ import annotations

import contextlib
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

import httpx

from graphrag.config import EMBEDDING_DIM

RETRYABLE = {408, 429, 502, 503, 504}
MAX_RETRY_AFTER_S = 10.0
EMBED_BATCH = 64
_rng = secrets.SystemRandom()


@dataclass(frozen=True)
class Usage:
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal = Decimal(0)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class LLMError(Exception):
    """The provider failed or returned something unusable. Message is safe to log."""


class InsufficientCredits(LLMError):
    """402 from the provider: the key's credit limit is used up."""


class ChatModel(Protocol):
    def chat_json(
        self, *, model: str, system: str, user: str, schema_name: str, schema: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]: ...


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]: ...


class OpenRouterClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_s: float = 60.0,
        *,
        embedding_model: str = "openai/text-embedding-3-small",
        embedding_usd_per_mtok: Decimal = Decimal("0.02"),
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        max_retries: int = 2,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key:
            raise ValueError("OpenRouter API key is not configured (GRAPHRAG_OPENROUTER_API_KEY)")
        self._http = http or httpx.Client(timeout=httpx.Timeout(timeout_s, connect=10.0))
        self._base = base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "X-Title": "graphrag",
        }
        self._embedding_model = embedding_model
        # Reasoning models (e.g. gpt-5-mini) reject `temperature`; with
        # require_parameters every endpoint would be filtered out. Only send it
        # when configured. `reasoning.effort` bounds hidden reasoning tokens,
        # which count against max_tokens.
        self._temperature = temperature
        self._reasoning_effort = reasoning_effort
        self._embedding_price = embedding_usd_per_mtok
        self._max_retries = max_retries
        self._sleep = sleep

    # ------------------------------------------------------------------ http
    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        last: str = "no attempt made"
        for attempt in range(self._max_retries + 1):
            try:
                resp = self._http.post(f"{self._base}{path}", json=body, headers=self._headers)
            except httpx.TimeoutException:
                last = "timeout"
                self._backoff(attempt, None)
                continue
            except httpx.TransportError as e:
                last = f"network error: {type(e).__name__}"
                self._backoff(attempt, None)
                continue

            if resp.status_code == 200:
                try:
                    data = resp.json()
                except ValueError as e:
                    raise LLMError("provider returned invalid JSON") from e
                if not isinstance(data, dict):
                    raise LLMError("provider returned a non-object response")
                if "error" in data:
                    raise LLMError(f"provider error: {_error_message(data)}")
                return data
            if resp.status_code == 402:
                raise InsufficientCredits("OpenRouter credit limit reached")
            if resp.status_code in RETRYABLE:
                last = f"HTTP {resp.status_code}"
                self._backoff(attempt, resp.headers.get("Retry-After"))
                continue
            raise LLMError(f"HTTP {resp.status_code}: {_error_message(_safe_json(resp))}")
        raise LLMError(f"provider unavailable after {self._max_retries + 1} attempts ({last})")

    def _backoff(self, attempt: int, retry_after: str | None) -> None:
        if attempt >= self._max_retries:
            return
        delay = 0.5 * 2**attempt + _rng.uniform(0, 0.25)
        if retry_after:
            with contextlib.suppress(ValueError):  # unparseable Retry-After: keep our own backoff
                delay = max(delay, min(float(retry_after), MAX_RETRY_AFTER_S))
        self._sleep(delay)

    # ------------------------------------------------------------------ chat
    def chat_json(
        self, *, model: str, system: str, user: str, schema_name: str, schema: dict[str, Any], max_tokens: int
    ) -> tuple[dict[str, Any], Usage]:
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            },
            # only route to providers that actually enforce the schema
            "provider": {"require_parameters": True},
            "max_tokens": max_tokens,
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        if self._reasoning_effort:
            body["reasoning"] = {"effort": self._reasoning_effort}
        data = self._post("/chat/completions", body)
        try:
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError("response has no message content") from e
        finish = choice.get("finish_reason")
        if finish == "length" or (content in (None, "") and finish):
            raise LLMError(
                f"model output was truncated (finish_reason={finish}, max_tokens={max_tokens});"
                " raise max_tokens or lower the reasoning effort"
            )
        if not isinstance(content, str):
            raise LLMError("message content is not text")
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as e:
            raise LLMError("model output is not valid JSON") from e
        if not isinstance(parsed, dict):
            raise LLMError("model output is not a JSON object")
        return parsed, _usage(data, model)

    # ------------------------------------------------------------ embeddings
    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        vectors: list[list[float]] = []
        prompt_tokens = 0
        reported_cost = Decimal(0)
        all_reported = True
        for i in range(0, len(texts), EMBED_BATCH):
            batch = texts[i : i + EMBED_BATCH]
            data = self._post("/embeddings", {"model": self._embedding_model, "input": batch})
            items = data.get("data")
            if not isinstance(items, list) or len(items) != len(batch):
                raise LLMError("embedding response has the wrong number of vectors")
            items = sorted(items, key=lambda d: d.get("index", 0) if isinstance(d, dict) else 0)
            for item in items:
                vec = item.get("embedding") if isinstance(item, dict) else None
                if not isinstance(vec, list) or len(vec) != EMBEDDING_DIM:
                    raise LLMError(f"embedding must have {EMBEDDING_DIM} dimensions")
                vectors.append([float(x) for x in vec])
            usage = data.get("usage") or {}
            prompt_tokens += int(usage.get("prompt_tokens") or usage.get("total_tokens") or 0)
            if isinstance(usage.get("cost"), int | float):
                reported_cost += Decimal(str(usage["cost"]))
            else:
                all_reported = False
        # Prefer the provider's reported cost; estimate from tokens if it's missing.
        estimate = self._embedding_price * Decimal(prompt_tokens) / Decimal(1_000_000)
        cost = reported_cost if all_reported else estimate
        return vectors, Usage(self._embedding_model, prompt_tokens, 0, cost)


def _usage(data: dict[str, Any], model: str) -> Usage:
    u = data.get("usage") or {}
    cost = u.get("cost")
    return Usage(
        model=str(data.get("model") or model),
        prompt_tokens=int(u.get("prompt_tokens") or 0),
        completion_tokens=int(u.get("completion_tokens") or 0),
        cost_usd=Decimal(str(cost)) if isinstance(cost, int | float) else Decimal(0),
    )


def _safe_json(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_message(data: dict[str, Any]) -> str:
    err = data.get("error")
    if isinstance(err, dict):
        return str(err.get("message", "unknown error"))[:300]
    return "unknown error"
