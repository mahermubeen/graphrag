"""Wiring: build real services from settings. `uvicorn graphrag.main:app`."""

from __future__ import annotations

import logging

import redis

from graphrag.answer import QueryService
from graphrag.api import Services, create_app
from graphrag.budget import Budget
from graphrag.config import Settings, get_settings
from graphrag.db import assert_restricted, make_pool
from graphrag.ingest import Ingestor
from graphrag.llm import OpenRouterClient
from graphrag.ratelimit import RateLimiter


def build_services(settings: Settings) -> Services:
    pool = make_pool(settings.database_url)
    if settings.require_restricted_role:
        assert_restricted(pool)  # refuse to boot as a role that could bypass RLS
    client = OpenRouterClient(
        settings.openrouter_api_key.get_secret_value(),
        settings.openrouter_base_url,
        settings.llm_timeout_s,
        embedding_model=settings.embedding_model,
        embedding_usd_per_mtok=settings.embedding_usd_per_mtok,
        temperature=settings.temperature,
        reasoning_effort=settings.reasoning_effort or None,
    )
    budget = Budget(pool, settings.monthly_budget_usd, settings.ai_enabled)
    rds = redis.Redis.from_url(settings.redis_url, socket_timeout=0.2, socket_connect_timeout=0.5)
    return Services(
        settings=settings,
        pool=pool,
        redis=rds,
        ingestor=Ingestor(
            pool,
            client,
            client,
            budget,
            extract_model=settings.extract_model,
            chunk_tokens=settings.chunk_tokens,
            chunk_overlap=settings.chunk_overlap,
        ),
        queries=QueryService(
            pool,
            client,
            client,
            budget,
            rds,
            answer_model=settings.answer_model,
            embedding_model=settings.embedding_model,
            top_k=settings.top_k,
            graph_depth=settings.graph_depth,
            graph_max_nodes=settings.graph_max_nodes,
        ),
        budget=budget,
        api_limiter=RateLimiter(rds, settings.rate_limit_per_minute * 4, 60_000, "graphrag:rl:api:"),
        query_limiter=RateLimiter(rds, settings.rate_limit_per_minute, 60_000, "graphrag:rl:query:"),
    )


logging.basicConfig(
    level=logging.INFO, format='{"level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}'
)
app = create_app(lambda: build_services(get_settings()), eager=True)
