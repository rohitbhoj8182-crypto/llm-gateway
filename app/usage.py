"""Cost and usage tracking.

Every request writes one row to Postgres (the source of truth). The current month's spend
per key is also kept as a Redis counter so the budget check on the hot path is one GET.
Writes happen off the request path so a slow database never adds latency to responses.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import case, func, select

from app.db import UsageLog, utcnow

logger = logging.getLogger("gateway.usage")

_pending: set[asyncio.Task] = set()


def fire_and_forget(coro) -> None:
    task = asyncio.create_task(coro)
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain_pending() -> None:
    """Wait for queued usage writes (used on shutdown and in tests)."""
    while _pending:
        await asyncio.gather(*list(_pending), return_exceptions=True)


def _month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def spend_key(key_id: int, now: datetime | None = None) -> str:
    now = now or utcnow()
    return f"spend:{key_id}:{now:%Y%m}"


async def current_spend(state, key_id: int) -> float:
    k = spend_key(key_id)
    cached = await state.redis.get(k)
    if cached is not None:
        return float(cached)
    # Counter missing (new month, or Redis was flushed): rebuild it from Postgres.
    async with state.sessionmaker() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(UsageLog.cost_usd), 0.0)).where(
                UsageLog.api_key_id == key_id,
                UsageLog.created_at >= _month_start(utcnow()),
            )
        )
    await state.redis.set(k, str(total or 0.0), ex=40 * 86400, nx=True)
    return float(total or 0.0)


async def record_usage(state, **fields) -> None:
    try:
        async with state.sessionmaker() as session:
            session.add(UsageLog(**fields))
            await session.commit()
        cost = fields.get("cost_usd") or 0.0
        if cost > 0:
            await state.redis.incrbyfloat(spend_key(fields["api_key_id"]), cost)
    except Exception:
        # Accounting must never break serving; the failure is logged and alertable.
        logger.exception("failed to record usage")


async def usage_summary(state, key_id: int, days: int) -> dict:
    since = utcnow() - timedelta(days=days)
    stmt = (
        select(
            UsageLog.model,
            func.count().label("requests"),
            func.sum(case((UsageLog.cached.is_(True), 1), else_=0)).label("cache_hits"),
            func.sum(case((UsageLog.status == "error", 1), else_=0)).label("errors"),
            func.sum(UsageLog.prompt_tokens).label("prompt_tokens"),
            func.sum(UsageLog.completion_tokens).label("completion_tokens"),
            func.sum(UsageLog.cost_usd).label("cost_usd"),
            func.avg(UsageLog.latency_ms).label("avg_latency_ms"),
        )
        .where(UsageLog.api_key_id == key_id, UsageLog.created_at >= since)
        .group_by(UsageLog.model)
        .order_by(UsageLog.model)
    )
    async with state.sessionmaker() as session:
        rows = (await session.execute(stmt)).all()

    by_model = [
        {
            "model": r.model,
            "requests": r.requests,
            "cache_hits": int(r.cache_hits or 0),
            "errors": int(r.errors or 0),
            "prompt_tokens": int(r.prompt_tokens or 0),
            "completion_tokens": int(r.completion_tokens or 0),
            "cost_usd": round(float(r.cost_usd or 0), 6),
            "avg_latency_ms": round(float(r.avg_latency_ms or 0), 1),
        }
        for r in rows
    ]
    return {
        "since": since.isoformat(),
        "days": days,
        "total_requests": sum(m["requests"] for m in by_model),
        "total_cost_usd": round(sum(m["cost_usd"] for m in by_model), 6),
        "month_to_date_cost_usd": round(await current_spend(state, key_id), 6),
        "by_model": by_model,
    }

