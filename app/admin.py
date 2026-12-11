"""Admin API: key management and provider controls. Protected by ADMIN_TOKEN."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app.auth import auth_cache_key, generate_key, hash_key, require_admin
from app.db import ApiKey
from app.errors import GatewayError
from app.providers import MockProvider
from app.providers.mock import chaos_key
from app.schemas import ChaosRequest, CreateKeyRequest

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


def _key_out(row: ApiKey) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "key_prefix": row.key_prefix,
        "rpm_limit": row.rpm_limit,
        "monthly_budget_usd": row.monthly_budget_usd,
        "active": row.active,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.post("/keys", status_code=201)
async def create_key(body: CreateKeyRequest, request: Request):
    state = request.app.state
    raw = generate_key()
    row = ApiKey(
        name=body.name,
        key_prefix=raw[:10],
        key_hash=hash_key(raw),
        rpm_limit=body.rpm_limit or state.settings.default_rpm,
        monthly_budget_usd=body.monthly_budget_usd,
        active=True,
    )
    async with state.sessionmaker() as session:
        session.add(row)
        await session.commit()
        await session.refresh(row)
    # The raw key is returned once and never stored.
    return {**_key_out(row), "key": raw}


@router.get("/keys")
async def list_keys(request: Request):
    async with request.app.state.sessionmaker() as session:
        rows = (await session.scalars(select(ApiKey).order_by(ApiKey.id))).all()
    return {"data": [_key_out(r) for r in rows]}


@router.delete("/keys/{key_id}")
async def revoke_key(key_id: int, request: Request):
    state = request.app.state
    async with state.sessionmaker() as session:
        row = await session.get(ApiKey, key_id)
        if row is None:
            raise GatewayError(404, "Key not found", "not_found_error")
        row.active = False
        await session.commit()
        key_hash = row.key_hash
    await state.redis.delete(auth_cache_key(key_hash))  # takes effect immediately
    return {"id": key_id, "active": False}


@router.get("/providers")
async def provider_status(request: Request):
    state = request.app.state
    out = []
    for name, provider in sorted(state.router.providers.items()):
        entry = {
            "name": name,
            "type": type(provider).__name__,
            "circuit": await state.breaker.state(name),
        }
        if isinstance(provider, MockProvider):
            override = await state.redis.get(chaos_key(name))
            entry["failure_rate"] = float(override) if override is not None else provider.failure_rate
        out.append(entry)
    return {"data": out}


@router.post("/providers/{name}/chaos")
async def set_chaos(name: str, body: ChaosRequest, request: Request):
    """Make a mock provider fail a fraction of calls, cluster-wide (for demos and drills)."""
    state = request.app.state
    if not isinstance(state.router.providers.get(name), MockProvider):
        raise GatewayError(400, "Chaos can only be set on mock providers", "invalid_request_error")
    await state.redis.set(chaos_key(name), str(body.failure_rate))
    return {"name": name, "failure_rate": body.failure_rate}


@router.post("/providers/{name}/reset")
async def reset_circuit(name: str, request: Request):
    state = request.app.state
    if name not in state.router.providers:
        raise GatewayError(404, "Unknown provider", "not_found_error")
    await state.breaker.record_success(name)
    await state.redis.delete(chaos_key(name))
    return {"name": name, "circuit": "closed"}
