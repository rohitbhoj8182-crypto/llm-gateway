"""Prometheus metrics. Run one worker per container and scale with containers,
so the default (single-process) registry is correct."""

from prometheus_client import Counter, Histogram

LATENCY_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

HTTP_REQUESTS = Counter(
    "gateway_http_requests_total", "HTTP requests by route and status", ["route", "status"]
)
HTTP_LATENCY = Histogram(
    "gateway_http_request_duration_seconds", "End-to-end HTTP latency", ["route"],
    buckets=LATENCY_BUCKETS,
)
CHAT_REQUESTS = Counter(
    "gateway_chat_requests_total", "Chat completions by model alias and outcome", ["model", "outcome"]
)
PROVIDER_REQUESTS = Counter(
    "gateway_provider_requests_total", "Upstream calls by provider and outcome", ["provider", "outcome"]
)
PROVIDER_LATENCY = Histogram(
    "gateway_provider_duration_seconds", "Upstream call latency", ["provider"],
    buckets=LATENCY_BUCKETS,
)
CACHE = Counter("gateway_cache_total", "Cache lookups", ["result"])
RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests rejected by the rate limiter")
FAILOVERS = Counter("gateway_failovers_total", "Requests served by a non-primary target", ["model"])
CIRCUIT_OPENED = Counter("gateway_circuit_opened_total", "Times a provider circuit opened", ["provider"])
CIRCUIT_SKIPPED = Counter(
    "gateway_circuit_skipped_total", "Targets skipped because the circuit was open", ["provider"]
)
TOKENS = Counter("gateway_tokens_total", "Tokens processed", ["provider", "kind"])
COST = Counter("gateway_cost_usd_total", "Estimated upstream spend in USD", ["provider"])
