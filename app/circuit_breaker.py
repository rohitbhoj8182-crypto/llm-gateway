"""Circuit breaker per provider, with state in Redis so all replicas share it.

closed     -> requests flow; failures are counted in a fixed window
open       -> after `threshold` failures in the window; requests skip this provider
half_open  -> once the cooldown passes, exactly one request cluster-wide is let through
              as a probe; success closes the circuit, failure re-opens it
"""

import time

from redis.asyncio import Redis

from app import metrics


class CircuitBreaker:
    def __init__(self, redis: Redis, threshold: int, window_s: int, cooldown_s: int):
        self.redis = redis
        self.threshold = threshold
        self.window_s = window_s
        self.cooldown_s = cooldown_s

    @staticmethod
    def _k(provider: str, part: str) -> str:
        return f"cb:{provider}:{part}"

    async def state(self, provider: str) -> str:
        open_until = await self.redis.get(self._k(provider, "open_until"))
        if open_until is None:
            return "closed"
        return "open" if time.time() < float(open_until) else "half_open"

    async def allow(self, provider: str) -> bool:
        state = await self.state(provider)
        if state == "closed":
            return True
        if state == "open":
            return False
        # half_open: SET NX means only one replica's request wins the probe slot.
        return bool(
            await self.redis.set(self._k(provider, "probe"), "1", nx=True, ex=self.cooldown_s)
        )

    async def record_success(self, provider: str) -> None:
        await self.redis.delete(
            self._k(provider, "failures"),
            self._k(provider, "open_until"),
            self._k(provider, "probe"),
        )

    async def record_failure(self, provider: str) -> None:
        failures_key = self._k(provider, "failures")
        failures = await self.redis.incr(failures_key)
        if failures == 1:
            await self.redis.expire(failures_key, self.window_s)

        was_tripped = await self.redis.exists(self._k(provider, "open_until"))
        if was_tripped or failures >= self.threshold:
            # A failed half-open probe, or too many failures: (re)open for a full cooldown.
            await self.redis.set(
                self._k(provider, "open_until"),
                str(time.time() + self.cooldown_s),
                ex=self.cooldown_s * 10,
            )
            await self.redis.delete(failures_key, self._k(provider, "probe"))
            metrics.CIRCUIT_OPENED.labels(provider).inc()
