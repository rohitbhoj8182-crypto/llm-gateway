import logging
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis
from sqlalchemy import text

from app import admin, api, metrics
from app.cache import ResponseCache
from app.circuit_breaker import CircuitBreaker
from app.config import Settings, get_settings
from app.db import init_db, make_engine, make_sessionmaker
from app.errors import GatewayError, gateway_error_handler
from app.logging_setup import log, request_id_var, setup_logging
from app.ratelimit import RateLimiter
from app.router import Router
from app.usage import drain_pending

logger = logging.getLogger("gateway")
_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def create_app(settings: Settings | None = None, redis: Redis | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(settings.log_level)
        state = app.state
        state.settings = settings
        state.redis = redis or Redis.from_url(settings.redis_url, decode_responses=True)
        state.engine = make_engine(settings.database_url)
        await init_db(state.engine)
        state.sessionmaker = make_sessionmaker(state.engine)
        state.breaker = CircuitBreaker(
            state.redis, settings.cb_failure_threshold, settings.cb_window_s, settings.cb_cooldown_s
        )
        state.limiter = RateLimiter(state.redis)
        state.cache = ResponseCache(state.redis, settings.cache_ttl_s)
        state.router = Router.from_config(settings.routes_file, settings, state.redis, state.breaker)
        log(logger, "gateway started")
        yield
        await drain_pending()
        await state.router.close()
        await state.engine.dispose()
        if redis is None:
            await state.redis.aclose()

    app = FastAPI(title="LLM Gateway", version="1.0.0", lifespan=lifespan)
    app.add_exception_handler(GatewayError, gateway_error_handler)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"error": {"message": "Invalid request", "type": "invalid_request_error",
                               "details": exc.errors()}},
        )

    @app.middleware("http")
    async def observe(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _SAFE_REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["x-request-id"] = rid
            return response
        finally:
            elapsed = time.perf_counter() - started
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            if path != "/metrics":
                metrics.HTTP_REQUESTS.labels(path, str(status)).inc()
                metrics.HTTP_LATENCY.labels(path).observe(elapsed)
                log(logger, "request", method=request.method, path=path, status=status,
                    duration_ms=round(elapsed * 1000, 1))
            request_id_var.reset(token)

    app.include_router(api.router)
    app.include_router(admin.router)

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(request: Request):
        checks = {}
        try:
            await request.app.state.redis.ping()
            checks["redis"] = "ok"
        except Exception as e:  # noqa: BLE001
            checks["redis"] = f"error: {e}"
        try:
            async with request.app.state.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            checks["database"] = "ok"
        except Exception as e:  # noqa: BLE001
            checks["database"] = f"error: {e}"
        ok = all(v == "ok" for v in checks.values())
        return JSONResponse({"status": "ok" if ok else "degraded", **checks}, status_code=200 if ok else 503)

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app()
