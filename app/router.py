"""Model routing with ordered failover.

Each model alias maps to an ordered list of (provider, model) targets. The router tries
them in order, skipping any provider whose circuit is open, and stops at the first success.
"""

import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import yaml
from redis.asyncio import Redis

from app import metrics
from app.circuit_breaker import CircuitBreaker
from app.config import Settings
from app.logging_setup import log
from app.providers import (
    AnthropicProvider,
    MockProvider,
    OpenAIProvider,
    Provider,
    ProviderError,
    ProviderResult,
)

logger = logging.getLogger("gateway.router")

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _expand_env(text: str) -> str:
    """Expand ${VAR} and ${VAR:-default} in the routes file."""
    return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), text)


@dataclass(frozen=True)
class Target:
    provider: str
    model: str
    input_price: float = 0.0  # USD per 1M input tokens
    output_price: float = 0.0  # USD per 1M output tokens

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (prompt_tokens * self.input_price + completion_tokens * self.output_price) / 1_000_000


@dataclass
class RouteResult:
    result: ProviderResult
    target: Target
    attempts: int
    cost_usd: float


class UnknownModel(Exception):
    pass


class AllTargetsFailed(Exception):
    def __init__(self, errors: list[str], attempts: int):
        super().__init__("; ".join(errors) or "no targets available")
        self.errors = errors
        self.attempts = attempts


class Router:
    def __init__(
        self,
        providers: dict[str, Provider],
        routes: dict[str, list[Target]],
        breaker: CircuitBreaker,
        max_attempts: int,
    ):
        self.providers = providers
        self.routes = routes
        self.breaker = breaker
        self.max_attempts = max_attempts

    @classmethod
    def from_config(cls, path: str, settings: Settings, redis: Redis, breaker: CircuitBreaker) -> "Router":
        config = yaml.safe_load(_expand_env(Path(path).read_text()))
        providers: dict[str, Provider] = {}

        for name, spec in (config.get("providers") or {}).items():
            kind = spec.get("type")
            if kind == "mock":
                providers[name] = MockProvider(
                    name,
                    redis=redis,
                    latency_ms=float(spec.get("latency_ms", 50)),
                    jitter_ms=float(spec.get("jitter_ms", 15)),
                    failure_rate=float(spec.get("failure_rate", 0) or 0),
                )
            elif kind == "openai":
                if not settings.openai_api_key:
                    log(logger, "provider disabled: OPENAI_API_KEY not set", logging.WARNING, provider=name)
                    continue
                providers[name] = OpenAIProvider(
                    name, settings.openai_api_key, settings.provider_timeout_s, spec.get("base_url")
                )
            elif kind == "anthropic":
                if not settings.anthropic_api_key:
                    log(logger, "provider disabled: ANTHROPIC_API_KEY not set", logging.WARNING, provider=name)
                    continue
                providers[name] = AnthropicProvider(
                    name, settings.anthropic_api_key, settings.provider_timeout_s
                )
            else:
                raise ValueError(f"provider {name!r}: unknown type {kind!r}")

        routes: dict[str, list[Target]] = {}
        for alias, targets in (config.get("routes") or {}).items():
            usable = [
                Target(
                    provider=t["provider"],
                    model=t["model"],
                    input_price=float(t.get("input_price", 0)),
                    output_price=float(t.get("output_price", 0)),
                )
                for t in targets
                if t["provider"] in providers
            ]
            if usable:
                routes[alias] = usable
            else:
                log(logger, "route disabled: no enabled providers", logging.WARNING, model=alias)

        log(logger, "router loaded", providers=sorted(providers), models=sorted(routes))
        return cls(providers, routes, breaker, settings.max_attempts)

    def has_model(self, alias: str) -> bool:
        return alias in self.routes

    async def complete(self, req) -> RouteResult:
        targets = self.routes.get(req.model)
        if not targets:
            raise UnknownModel(req.model)

        errors: list[str] = []
        attempts = 0
        for target in targets:
            if attempts >= self.max_attempts:
                break
            if not await self.breaker.allow(target.provider):
                metrics.CIRCUIT_SKIPPED.labels(target.provider).inc()
                errors.append(f"{target.provider}: circuit open")
                continue

            attempts += 1
            provider = self.providers[target.provider]
            started = time.perf_counter()
            try:
                result = await provider.chat(req, target.model)
            except ProviderError as e:
                metrics.PROVIDER_LATENCY.labels(target.provider).observe(time.perf_counter() - started)
                metrics.PROVIDER_REQUESTS.labels(target.provider, "error").inc()
                log(logger, "upstream call failed", logging.WARNING,
                    provider=target.provider, model=target.model, status=e.status,
                    retryable=e.retryable, error=e.message)
                if not e.retryable:
                    raise
                await self.breaker.record_failure(target.provider)
                errors.append(str(e))
                continue

            metrics.PROVIDER_LATENCY.labels(target.provider).observe(time.perf_counter() - started)
            metrics.PROVIDER_REQUESTS.labels(target.provider, "success").inc()
            await self.breaker.record_success(target.provider)
            if target is not targets[0]:
                metrics.FAILOVERS.labels(req.model).inc()
            return RouteResult(
                result=result,
                target=target,
                attempts=attempts,
                cost_usd=target.cost(result.prompt_tokens, result.completion_tokens),
            )

        raise AllTargetsFailed(errors, attempts)

    async def close(self) -> None:
        for provider in self.providers.values():
            await provider.close()
