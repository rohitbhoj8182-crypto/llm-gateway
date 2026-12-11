"""A fake upstream for local development, demos, tests and load tests (no API spend).

Its failure rate can be changed at runtime for the whole cluster through Redis
(POST /admin/providers/{name}/chaos), which makes failover and the circuit breaker
easy to demonstrate.
"""

import asyncio
import random

from redis.asyncio import Redis

from app.providers.base import Provider, ProviderError, ProviderResult
from app.schemas import ChatRequest


def chaos_key(provider: str) -> str:
    return f"chaos:{provider}"


class MockProvider(Provider):
    def __init__(
        self,
        name: str,
        redis: Redis | None = None,
        latency_ms: float = 50,
        jitter_ms: float = 15,
        failure_rate: float = 0.0,
    ):
        super().__init__(name)
        self.redis = redis
        self.latency_ms = latency_ms
        self.jitter_ms = jitter_ms
        self.failure_rate = failure_rate

    async def _current_failure_rate(self) -> float:
        if self.redis is not None:
            override = await self.redis.get(chaos_key(self.name))
            if override is not None:
                return float(override)
        return self.failure_rate

    async def chat(self, req: ChatRequest, model: str) -> ProviderResult:
        delay_ms = max(0.0, random.gauss(self.latency_ms, self.jitter_ms))
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000)

        if random.random() < await self._current_failure_rate():
            raise ProviderError(self.name, "simulated upstream failure", 503)

        last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
        text = f"[{self.name}/{model}] {last_user[:200]}"
        prompt_tokens = sum(len(m.content.split()) + 4 for m in req.messages)
        completion_tokens = len(text.split())
        if req.max_tokens is not None:
            completion_tokens = min(completion_tokens, req.max_tokens)
        return ProviderResult(text, "stop", prompt_tokens, completion_tokens)
