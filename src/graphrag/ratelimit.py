"""Distributed sliding-window rate limit in Redis.

Same algorithm and Lua script as the Go project redis-rate-limiter
(limiter/redislimiter/sliding_window.lua): one atomic script per decision,
time from Redis, one hash per caller with a TTL of two windows."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import redis

SLIDING_WINDOW_LUA = """
local limit  = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local cost   = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cur_start = now - (now % window)
local elapsed = now - cur_start
local reset = window - elapsed
local h = redis.call('HMGET', KEYS[1], 's', 'c', 'p')
local s    = tonumber(h[1])
local cur  = tonumber(h[2]) or 0
local prev = tonumber(h[3]) or 0
if s ~= cur_start then
  if s == cur_start - window then prev = cur else prev = 0 end
  cur = 0
end
local used = prev * ((window - elapsed) / window) + cur
if used + cost > limit then
  local retry = reset
  local room = limit - cur - cost
  if prev > 0 and room >= 0 then
    retry = math.ceil(window * (1 - room / prev)) - elapsed
  end
  if retry < 1 then retry = 1 end
  return {0, math.max(0, math.floor(limit - used)), retry, reset}
end
cur = cur + cost
redis.call('HSET', KEYS[1], 's', cur_start, 'c', cur, 'p', prev)
redis.call('PEXPIRE', KEYS[1], window * 2)
return {1, math.max(0, math.floor(limit - used - cost)), 0, reset}
"""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_ms: int
    reset_after_ms: int


class RateLimiter:
    def __init__(self, client: redis.Redis, limit: int, window_ms: int, prefix: str = "graphrag:rl:") -> None:
        if limit <= 0 or window_ms <= 0:
            raise ValueError("limit and window must be positive")
        self._script: Any = client.register_script(SLIDING_WINDOW_LUA)
        self._limit = limit
        self._window = window_ms
        self._prefix = prefix

    def allow(self, key: str, cost: int = 1) -> Decision:
        safe = key.replace("{", "(").replace("}", ")")[:200]
        vals = self._script(keys=[f"{self._prefix}{{{safe}}}"], args=[self._limit, self._window, cost])
        allowed, remaining, retry, reset = (int(v) for v in vals)
        return Decision(allowed == 1, self._limit, remaining, retry, reset)
