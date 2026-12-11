"""Public API: OpenAI-compatible chat completions, model list, and per-key usage."""

import logging
import time

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from app import metrics
from app.auth import Principal, require_key
from app.cache import cache_key, is_cacheable
from app.errors import GatewayError
from app.logging_setup import log, request_id_var
from app.providers import ProviderError
from app.router import AllTargetsFailed
from app.schemas import ChatRequest, ChatResponse, Choice, Message, Usage
from app.usage import current_spend, fire_and_forget, record_usage, usage_summary

logger = logging.getLogger("gateway.api")
router = APIRouter()


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatRequest, request: Request, principal: Principal = Depends(require_key)
):
    state = request.app.state
    started = time.perf_counter()
    rid = request_id_var.get()

    if body.stream:
        raise GatewayError(400, "stream=true is not supported yet", "invalid_request_error")
    if not state.router.has_model(body.model):
        raise GatewayError(
            404, f"Unknown model {body.model!r}. See GET /v1/models.", "not_found_error"
        )

    # 1. Rate limit (distributed token bucket)
    rl = await state.limiter.hit(principal.id, principal.rpm_limit)
    headers = {
        "x-ratelimit-limit-requests": str(rl.limit),
        "x-ratelimit-remaining-requests": str(rl.remaining),
    }
    if not rl.allowed:
        metrics.RATE_LIMITED.inc()
        metrics.CHAT_REQUESTS.labels(body.model, "rate_limited").inc()
        raise GatewayError(
            429, "Rate limit exceeded", "rate_limit_error",
            {**headers, "retry-after": str(rl.retry_after_s)},
        )

    # 2. Monthly budget
    if principal.monthly_budget_usd is not None:
        spent = await current_spend(state, principal.id)
        if spent >= principal.monthly_budget_usd:
            metrics.CHAT_REQUESTS.labels(body.model, "budget_exceeded").inc()
            raise GatewayError(
                402,
                f"Monthly budget of ${principal.monthly_budget_usd:.2f} is used up "
                f"(spent ${spent:.4f})",
                "budget_exceeded",
                headers,
            )

    usage_base = {"request_id": rid, "api_key_id": principal.id, "model": body.model}

    # 3. Cache
    cacheable = is_cacheable(body, request.headers.get("x-gateway-cache"))
    ckey = None
    if cacheable:
        scope = str(principal.id) if state.settings.cache_scope == "key" else "global"
        ckey = cache_key(body, scope)
        hit = await state.cache.get(ckey)
        if hit is not None:
            metrics.CACHE.labels("hit").inc()
            metrics.CHAT_REQUESTS.labels(body.model, "cache_hit").inc()
            hit.id = f"chatcmpl-{rid}"
            fire_and_forget(record_usage(
                state, **usage_base, status="cache_hit", cached=True,
                prompt_tokens=hit.usage.prompt_tokens,
                completion_tokens=hit.usage.completion_tokens,
                cost_usd=0.0, latency_ms=_elapsed_ms(started),
            ))
            return JSONResponse(hit.model_dump(), headers={**headers, "x-cache": "HIT"})
        metrics.CACHE.labels("miss").inc()

    # 4. Route to a provider, failing over as needed
    try:
        routed = await state.router.complete(body)
    except ProviderError as e:
        # The upstream rejected the request itself; trying other providers will not help.
        metrics.CHAT_REQUESTS.labels(body.model, "client_error").inc()
        fire_and_forget(record_usage(
            state, **usage_base, provider=e.provider, status="error", attempts=1,
            latency_ms=_elapsed_ms(started), error=e.message[:500],
        ))
        raise GatewayError(
            e.status or 400, f"Upstream rejected the request: {e.message}",
            "invalid_request_error", headers,
        )
    except AllTargetsFailed as e:
        metrics.CHAT_REQUESTS.labels(body.model, "upstream_unavailable").inc()
        fire_and_forget(record_usage(
            state, **usage_base, status="error", attempts=e.attempts,
            latency_ms=_elapsed_ms(started), error=str(e)[:500],
        ))
        log(logger, "all targets failed", logging.ERROR, model=body.model, errors=e.errors)
        raise GatewayError(
            503, f"All upstream providers failed or are unavailable: {e}",
            "upstream_unavailable", {**headers, "retry-after": "5"},
        )

    res, target = routed.result, routed.target
    resp = ChatResponse(
        id=f"chatcmpl-{rid}",
        created=int(time.time()),
        model=body.model,
        choices=[Choice(message=Message(role="assistant", content=res.content),
                        finish_reason=res.finish_reason)],
        usage=Usage(prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens,
                    total_tokens=res.prompt_tokens + res.completion_tokens),
    )
    if ckey and res.finish_reason == "stop":  # never cache truncated or filtered output
        await state.cache.set(ckey, resp)

    metrics.CHAT_REQUESTS.labels(body.model, "success").inc()
    metrics.TOKENS.labels(target.provider, "prompt").inc(res.prompt_tokens)
    metrics.TOKENS.labels(target.provider, "completion").inc(res.completion_tokens)
    metrics.COST.labels(target.provider).inc(routed.cost_usd)

    fire_and_forget(record_usage(
        state, **usage_base, provider=target.provider, provider_model=target.model,
        status="success", attempts=routed.attempts,
        prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens,
        cost_usd=routed.cost_usd, latency_ms=_elapsed_ms(started),
    ))
    return JSONResponse(
        resp.model_dump(),
        headers={
            **headers,
            "x-cache": "MISS" if cacheable else "BYPASS",
            "x-gateway-provider": target.provider,
            "x-gateway-provider-model": target.model,
            "x-gateway-attempts": str(routed.attempts),
            "x-gateway-cost-usd": f"{routed.cost_usd:.8f}",
        },
    )


@router.get("/v1/models")
async def list_models(request: Request, _: Principal = Depends(require_key)):
    routes = request.app.state.router.routes
    return {
        "object": "list",
        "data": [
            {
                "id": alias,
                "object": "model",
                "owned_by": "llm-gateway",
                "targets": [f"{t.provider}/{t.model}" for t in targets],
            }
            for alias, targets in sorted(routes.items())
        ],
    }


@router.get("/v1/usage")
async def get_usage(
    request: Request,
    days: int = Query(30, ge=1, le=365),
    principal: Principal = Depends(require_key),
):
    return await usage_summary(request.app.state, principal.id, days)
