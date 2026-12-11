"""Distributed rate limiting: a token bucket per API key, kept in Redis.

The whole check-and-take runs as one Lua script, so it is atomic across every gateway
replica, and it reads Redis's own clock so replicas with skewed clocks still agree.
"""

from dataclasses import dataclass

from redis.asyncio import Redis

TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[1])
local refill_per_ms = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])

local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1]) or capacity
local ts = tonumber(state[2]) or now

tokens = math.min(capacity, tokens + math.max(0, now - ts) * refill_per_ms)

local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) / refill_per_ms)
end

redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / refill_per_ms) + 1000)
return {allowed, math.floor(tokens), retry_ms}
"""


@dataclass
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_s: int


class RateLimiter:
    def __init__(self, redis: Redis):
        self._script = redis.register_script(TOKEN_BUCKET_LUA)

    async def hit(self, key_id: int, rpm: int, cost: int = 1) -> RateLimitResult:
        """Bucket holds `rpm` tokens and refills at rpm/60s, so bursts up to rpm are allowed."""
        refill_per_ms = rpm / 60_000
        allowed, remaining, retry_ms = await self._script(
            keys=[f"rl:{key_id}"], args=[rpm, refill_per_ms, cost]
        )
        return RateLimitResult(
            allowed=bool(allowed),
            limit=rpm,
            remaining=int(remaining),
            retry_after_s=max(1, -(-int(retry_ms) // 1000)) if not allowed else 0,
        )
