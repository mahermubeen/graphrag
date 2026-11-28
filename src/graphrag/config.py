"""Settings from the environment, validated at startup (the app refuses to boot otherwise)."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EMBEDDING_DIM = 1536  # must match vector(1536) in src/graphrag/migrations/0001_init.sql


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="GRAPHRAG_", extra="ignore")

    database_url: str = "postgresql://postgres@127.0.0.1:5432/graphrag"
    # Owner/admin connection for migrations and admin CLI commands; defaults to
    # database_url for local development.
    admin_database_url: str = ""
    # Production: refuse to start unless database_url's role can't bypass RLS.
    require_restricted_role: bool = False
    redis_url: str = "redis://127.0.0.1:6379/0"

    # OpenRouter. The key lives only on the server; clients talk to this API.
    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    extract_model: str = "openai/gpt-5-mini"
    answer_model: str = "openai/gpt-5-mini"
    embedding_model: str = "openai/text-embedding-3-small"
    # Embedding responses don't report cost; estimate it from tokens.
    embedding_usd_per_mtok: Decimal = Decimal("0.02")
    llm_timeout_s: float = Field(default=60.0, gt=0, le=300)
    # Only sent when set: reasoning models reject `temperature`.
    temperature: float | None = Field(default=None, ge=0, le=2)
    # Bounds hidden reasoning tokens for reasoning models; empty string = don't send.
    reasoning_effort: Literal["", "minimal", "low", "medium", "high"] = "low"

    # Limits and budget caps
    max_upload_bytes: int = Field(default=2_000_000, gt=0, le=50_000_000)
    max_question_chars: int = Field(default=1000, gt=0, le=10_000)
    rate_limit_per_minute: int = Field(default=30, gt=0)
    monthly_budget_usd: Decimal = Field(default=Decimal("5"), gt=0)
    ai_enabled: bool = True  # manual kill switch

    # Retrieval
    top_k: int = Field(default=6, ge=1, le=20)
    graph_depth: int = Field(default=2, ge=0, le=3)
    graph_max_nodes: int = Field(default=40, ge=1, le=200)
    chunk_tokens: int = Field(default=350, ge=50, le=2000)
    chunk_overlap: int = Field(default=50, ge=0, le=500)

    @field_validator("chunk_overlap")
    @classmethod
    def _overlap_smaller_than_chunk(cls, v: int, info: object) -> int:
        data = getattr(info, "data", {})
        if v >= data.get("chunk_tokens", 350):
            raise ValueError("chunk_overlap must be smaller than chunk_tokens")
        return v

    @property
    def admin_url(self) -> str:
        return self.admin_database_url or self.database_url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
