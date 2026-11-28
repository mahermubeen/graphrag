"""Hard budget caps, checked before every paid call:
1. manual kill switch (GRAPHRAG_AI_ENABLED=false),
2. global monthly spend across all workspaces (GRAPHRAG_MONTHLY_BUDGET_USD),
3. per-workspace daily token quota (workspaces.daily_token_quota).
The provider-side key limit on OpenRouter is the last line behind these."""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from psycopg_pool import ConnectionPool

from graphrag.db import Conn, system_tx, tenant_tx
from graphrag.llm import Usage


class BudgetExceeded(Exception):
    def __init__(self, reason: str, *, global_cap: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.global_cap = global_cap


class Budget:
    def __init__(
        self, pool: ConnectionPool[Conn], monthly_budget_usd: Decimal, ai_enabled: bool = True
    ) -> None:
        self._pool = pool
        self._monthly = monthly_budget_usd
        self.ai_enabled = ai_enabled

    def month_spend(self) -> Decimal:
        with system_tx(self._pool) as conn:
            row = conn.execute(
                "select coalesce(sum(cost_usd), 0) as s from usage where at >= date_trunc('month', now())"
            ).fetchone()
        return Decimal(str(row["s"])) if row else Decimal(0)

    def tokens_today(self, workspace_id: UUID) -> tuple[int, int]:
        """(tokens used today, daily quota) for the workspace."""
        with tenant_tx(self._pool, workspace_id) as conn:
            row = conn.execute(
                "select w.daily_token_quota as quota,"
                " coalesce((select sum(prompt_tokens + completion_tokens) from usage"
                "           where at >= date_trunc('day', now())), 0) as used"
                " from workspaces w"
            ).fetchone()
        if row is None:
            raise BudgetExceeded("workspace not found")
        return int(str(row["used"])), int(str(row["quota"]))

    def check(self, workspace_id: UUID, estimated_tokens: int) -> None:
        if not self.ai_enabled:
            raise BudgetExceeded("AI features are switched off", global_cap=True)
        if self.month_spend() >= self._monthly:
            raise BudgetExceeded("the monthly AI budget is used up", global_cap=True)
        used, quota = self.tokens_today(workspace_id)
        if used + estimated_tokens > quota:
            raise BudgetExceeded(f"daily token quota reached ({used}/{quota})")

    def record(self, conn: Conn, kind: str, usage: Usage) -> None:
        """Record usage inside the caller's tenant transaction."""
        conn.execute(
            "insert into usage (workspace_id, kind, model, prompt_tokens, completion_tokens, cost_usd)"
            " values (app_workspace_id(), %s, %s, %s, %s, %s)",
            (kind, usage.model[:200], usage.prompt_tokens, usage.completion_tokens, usage.cost_usd),
        )

    def record_now(self, workspace_id: UUID, kind: str, usage: Usage) -> None:
        with tenant_tx(self._pool, workspace_id) as conn:
            self.record(conn, kind, usage)
