import json
from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx

from graphrag.config import EMBEDDING_DIM
from graphrag.llm import InsufficientCredits, LLMError, OpenRouterClient, Usage

BASE = "https://openrouter.test/api/v1"


def client(price: Decimal = Decimal("0.02")) -> OpenRouterClient:
    return OpenRouterClient(
        "sk-test", BASE, 5, http=httpx.Client(), sleep=lambda _: None, embedding_usd_per_mtok=price
    )


def chat_ok(content: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "m",
            "choices": [
                {"message": {"content": json.dumps(content) if not isinstance(content, str) else content}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.00012},
        },
    )


def ask(c: OpenRouterClient) -> tuple[dict[str, Any], Usage]:
    return c.chat_json(
        model="m", system="s", user="u", schema_name="x", schema={"type": "object"}, max_tokens=10
    )


@respx.mock
def test_chat_json_success_and_request_shape() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=chat_ok({"ok": True}))
    data, usage = ask(client())
    assert data == {"ok": True}
    assert usage.prompt_tokens == 10 and usage.cost_usd == Decimal("0.00012")
    body = json.loads(route.calls[0].request.content)
    assert body["response_format"]["type"] == "json_schema"
    assert body["provider"] == {"require_parameters": True}
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"


@respx.mock
def test_retries_429_then_succeeds() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(503),
            chat_ok({"a": 1}),
        ]
    )
    assert ask(client())[0] == {"a": 1}
    assert route.call_count == 3


@respx.mock
def test_gives_up_after_retries() -> None:
    respx.post(f"{BASE}/chat/completions").mock(return_value=httpx.Response(502))
    with pytest.raises(LLMError, match="unavailable after 3 attempts"):
        ask(client())


@respx.mock
def test_402_is_not_retried() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(402, json={"error": {"message": "no"}})
    )
    with pytest.raises(InsufficientCredits):
        ask(client())
    assert route.call_count == 1


@respx.mock
def test_timeout_is_retried() -> None:
    respx.post(f"{BASE}/chat/completions").mock(side_effect=[httpx.ReadTimeout("slow"), chat_ok({"a": 1})])
    assert ask(client())[0] == {"a": 1}


@respx.mock
@pytest.mark.parametrize("content", ["not json", "[1, 2]", None])
def test_bad_model_output(content: object) -> None:
    resp = httpx.Response(200, json={"choices": []}) if content is None else chat_ok(content)
    respx.post(f"{BASE}/chat/completions").mock(return_value=resp)
    with pytest.raises(LLMError):
        ask(client())


@respx.mock
def test_400_error_message_is_safe() -> None:
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(400, json={"error": {"message": "bad model"}})
    )
    with pytest.raises(LLMError, match="HTTP 400: bad model"):
        ask(client())


@respx.mock
def test_embeddings_batched_sorted_and_costed() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        inputs = json.loads(request.content)["input"]
        data = [{"index": i, "embedding": [float(i)] * EMBEDDING_DIM} for i in range(len(inputs))][::-1]
        return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 1000}})

    route = respx.post(f"{BASE}/embeddings").mock(side_effect=respond)
    vecs, usage = client(Decimal("0.02")).embed([f"t{i}" for i in range(70)])
    assert route.call_count == 2 and len(vecs) == 70
    assert vecs[1][0] == 1.0  # sorted by index, not response order
    assert usage.prompt_tokens == 2000 and usage.cost_usd == Decimal("0.00004")


@respx.mock
def test_embedding_dimension_checked() -> None:
    respx.post(f"{BASE}/embeddings").mock(
        return_value=httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})
    )
    with pytest.raises(LLMError, match="dimensions"):
        client().embed(["x"])


def test_missing_key_refused() -> None:
    with pytest.raises(ValueError):
        OpenRouterClient("")


@respx.mock
def test_temperature_and_reasoning_only_sent_when_configured() -> None:
    route = respx.post(f"{BASE}/chat/completions").mock(return_value=chat_ok({"a": 1}))
    ask(client())
    body = json.loads(route.calls[0].request.content)
    assert "temperature" not in body and "reasoning" not in body
    c = OpenRouterClient(
        "sk-test", BASE, 5, http=httpx.Client(), sleep=lambda _: None, temperature=0.0, reasoning_effort="low"
    )
    ask(c)
    body = json.loads(route.calls[1].request.content)
    assert body["temperature"] == 0.0 and body["reasoning"] == {"effort": "low"}


@respx.mock
@pytest.mark.parametrize("content", ["", None, '{"answer": "trunc'])
def test_truncated_output_is_a_clear_error(content: object) -> None:
    respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200, json={"choices": [{"finish_reason": "length", "message": {"content": content}}]}
        )
    )
    with pytest.raises(LLMError, match="truncated"):
        ask(client())


@respx.mock
def test_embedding_cost_prefers_the_reported_cost() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        n = len(json.loads(request.content)["input"])
        return httpx.Response(
            200,
            json={
                "data": [{"index": i, "embedding": [0.0] * EMBEDDING_DIM} for i in range(n)],
                "usage": {"prompt_tokens": 10, "cost": 0.0000012},
            },
        )

    respx.post(f"{BASE}/embeddings").mock(side_effect=respond)
    _, usage = client(Decimal("999")).embed(["a", "b"])
    assert usage.cost_usd == Decimal("0.0000012")  # not the (absurd) configured estimate
