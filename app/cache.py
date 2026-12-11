"""Exact-match response cache in Redis.

Default policy: cache only deterministic requests (temperature == 0). Clients can override
per request with the header `X-Gateway-Cache: force` or `X-Gateway-Cache: bypass`.
"""

import hashlib
import json

from redis.asyncio import Redis

from app.schemas import ChatRequest, ChatResponse


def is_cacheable(req: ChatRequest, header_value: str | None) -> bool:
    mode = (header_value or "").strip().lower()
    if mode == "bypass":
        return False
    if mode == "force":
        return True
    return req.temperature == 0


def cache_key(req: ChatRequest, scope: str) -> str:
    payload = req.model_dump(
        include={"model", "messages", "temperature", "top_p", "max_tokens", "stop"}
    )
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"cache:v1:{scope}:{digest}"


class ResponseCache:
    def __init__(self, redis: Redis, ttl_s: int):
        self.redis = redis
        self.ttl_s = ttl_s

    async def get(self, key: str) -> ChatResponse | None:
        raw = await self.redis.get(key)
        return ChatResponse.model_validate_json(raw) if raw else None

    async def set(self, key: str, resp: ChatResponse) -> None:
        await self.redis.set(key, resp.model_dump_json(), ex=self.ttl_s)
