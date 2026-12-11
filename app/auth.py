"""API-key authentication. Keys are stored as SHA-256 hashes; lookups are cached in Redis."""

import hashlib
import json
import secrets
from dataclasses import asdict, dataclass

from fastapi import Request
from sqlalchemy import select

from app.db import ApiKey
from app.errors import GatewayError

AUTH_CACHE_TTL_S = 60
NEGATIVE_CACHE_TTL_S = 30
_INVALID = "-"


@dataclass
class Principal:
    id: int
    name: str
    rpm_limit: int
    monthly_budget_usd: float | None


def generate_key() -> str:
    return "gw_" + secrets.token_urlsafe(32)


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def auth_cache_key(key_hash: str) -> str:
    return f"auth:{key_hash}"


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise GatewayError(401, "Missing bearer token", "authentication_error")
    return token.strip()


async def require_key(request: Request) -> Principal:
    key_hash = hash_key(_bearer(request))
    redis = request.app.state.redis
    ck = auth_cache_key(key_hash)

    cached = await redis.get(ck)
    if cached == _INVALID:
        raise GatewayError(401, "Invalid API key", "authentication_error")
    if cached:
        return Principal(**json.loads(cached))

    async with request.app.state.sessionmaker() as session:
        row = await session.scalar(
            select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.active.is_(True))
        )
    if row is None:
        # Cache misses briefly so a flood of bad keys does not hit Postgres on every request.
        await redis.set(ck, _INVALID, ex=NEGATIVE_CACHE_TTL_S)
        raise GatewayError(401, "Invalid API key", "authentication_error")

    principal = Principal(row.id, row.name, row.rpm_limit, row.monthly_budget_usd)
    await redis.set(ck, json.dumps(asdict(principal)), ex=AUTH_CACHE_TTL_S)
    return principal


async def require_admin(request: Request) -> None:
    token = _bearer(request)
    if not secrets.compare_digest(token, request.app.state.settings.admin_token):
        raise GatewayError(403, "Admin token required", "permission_error")
