# LLM Gateway

A service that sits between applications and LLM providers (OpenAI, Anthropic) and handles
**routing, failover, caching, distributed rate limiting, circuit breaking, budgets and cost
tracking** behind one OpenAI-compatible API.

Apps change one base URL and get:

- **One API for many providers.** Clients send OpenAI-format requests to a model alias such as `fast`; the gateway translates them for whichever provider serves the alias.
- **Failover.** If a provider errors, times out or rate-limits, the request moves to the next provider in the route.
- **Circuit breakers.** A failing provider is taken out of rotation for every replica at once, then tested again with a single probe request.
- **Distributed rate limiting.** Each API key gets a token bucket in Redis. The check is atomic, so the limit holds however many replicas run.
- **Response caching.** Repeated deterministic requests are served from Redis at zero upstream cost.
- **Cost tracking and budgets.** Token usage and cost are logged per request to Postgres. Monthly per-key budgets are enforced on the request path.
- **Observability.** The gateway exposes Prometheus metrics, ships a Grafana dashboard, writes JSON logs with a request ID on every line, and has health and readiness probes.

**Stack:** Python 3.12, FastAPI, PostgreSQL, Redis, Docker, nginx, Prometheus, Grafana, k6.

---

## Architecture

```mermaid
flowchart LR
    C[Client apps] -->|OpenAI-format HTTP| LB[nginx]
    LB --> G1[gateway replica 1]
    LB --> G2[gateway replica 2]
    LB --> G3[gateway replica 3]
    G1 & G2 & G3 <-->|rate limits · cache · breaker state · spend counters| R[(Redis)]
    G1 & G2 & G3 -->|API keys · usage log| P[(PostgreSQL)]
    G1 & G2 & G3 -->|failover chain| O[OpenAI]
    G1 & G2 & G3 --> A[Anthropic]
    G1 & G2 & G3 --> M[Mock providers]
    PR[Prometheus] -->|scrape /metrics| G1 & G2 & G3
    GF[Grafana] --> PR
```

Replicas hold no state of their own: anything that must agree across replicas (rate-limit buckets, circuit state, cache, spend) lives in Redis, and durable records live in Postgres. That is why the compose stack runs **3 replicas behind nginx** instead of one.

### Request path

```
POST /v1/chat/completions
  1. authenticate     SHA-256 of the bearer key -> Redis cache -> Postgres   (401)
  2. rate limit       token bucket, one atomic Lua script in Redis           (429 + Retry-After)
  3. budget           month-to-date spend counter in Redis                   (402)
  4. cache lookup     sha256(model, messages, params), scoped per key        (X-Cache: HIT)
  5. route            for each target in the alias's chain:
                        skip if circuit open -> call provider -> on failure, record it and try next
                                                                             (503 if all fail)
  6. respond          OpenAI-format body + X-Gateway-* headers
  7. record usage     async write to Postgres, spend counter += cost         (off the hot path)
```

---

## Quick start

### Option A: tests only (no Docker)

```bash
make install   # creates .venv
make test      # 25 tests: unit + end-to-end through the HTTP API (fakeredis + SQLite)
```

### Option B: the full stack (Docker)

```bash
cp .env.example .env          # optional: add OPENAI_API_KEY / ANTHROPIC_API_KEY
make up                       # 3 gateways + nginx + Postgres + Redis + Prometheus + Grafana
make demo                     # walks through every feature with curl
```

| URL | What |
|---|---|
| http://localhost:8000/docs | Gateway API (OpenAPI UI) |
| http://localhost:3000 | Grafana: **LLM Gateway** dashboard |
| http://localhost:9090 | Prometheus |

Without provider keys only the `mock` model is enabled. The mock providers simulate latency and failures at no cost, so the demo and load tests never spend money.

### Use it from the OpenAI SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="gw_...")  # a gateway key
resp = client.chat.completions.create(
    model="fast",  # alias: Claude Haiku first, falls back to GPT-4o-mini
    messages=[{"role": "user", "content": "Hello"}],
)
```

---

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/v1/chat/completions` | key | OpenAI-compatible chat completion |
| GET | `/v1/models` | key | Model aliases and their failover chains |
| GET | `/v1/usage?days=30` | key | Requests, tokens, cost, cache hits and latency per model |
| POST | `/admin/keys` | admin | Create a key `{name, rpm_limit, monthly_budget_usd}`; the raw key is returned once |
| GET | `/admin/keys` | admin | List keys (prefix only, never the secret) |
| DELETE | `/admin/keys/{id}` | admin | Revoke a key (takes effect immediately) |
| GET | `/admin/providers` | admin | Circuit state per provider |
| POST | `/admin/providers/{name}/chaos` | admin | Set a mock provider's failure rate cluster-wide `{failure_rate: 0..1}` |
| POST | `/admin/providers/{name}/reset` | admin | Close a circuit and clear chaos |
| GET | `/healthz`, `/readyz`, `/metrics` | none | Liveness, readiness (checks Redis and Postgres), Prometheus |

**Response headers:** `X-Request-ID`, `X-Cache` (`HIT` / `MISS` / `BYPASS`), `X-Gateway-Provider`, `X-Gateway-Provider-Model`, `X-Gateway-Attempts`, `X-Gateway-Cost-USD`, `X-RateLimit-Limit-Requests`, `X-RateLimit-Remaining-Requests`, `Retry-After`.

**Request headers:** `X-Gateway-Cache: force | bypass` overrides the cache policy for one request. `X-Request-ID` is propagated if supplied.

Errors use the OpenAI shape: `{"error": {"message": "...", "type": "rate_limit_error"}}`.

---

## Routing configuration

Routes live in [config/routes.yaml](config/routes.yaml). An alias is an ordered failover chain with prices for cost tracking:

```yaml
routes:
  fast:
    - { provider: anthropic, model: claude-haiku-5-5, input_price: 0.10, output_price: 0.50 }
    - { provider: openai,    model: gpt-4o-mini,      input_price: 0.15, output_price: 0.60 }
```

Prices are USD per 1M tokens. A provider with no API key is disabled at startup, and its targets are dropped from every route. Check model names and prices against each provider's pricing page before relying on the numbers.

---

## Design decisions

**The rate limiter is a token bucket in a single Lua script.** A read-modify-write from application code would race between replicas. The script checks and takes a token atomically inside Redis, and it reads the time from Redis (`TIME`) rather than from the app server, so replicas with clock skew still agree. A token bucket allows short bursts up to the per-minute limit while holding the average rate, which suits bursty LLM traffic better than a fixed window. Run `make loadtest-ratelimit` to check that the limit holds across 3 replicas.

**Circuit-breaker state lives in Redis, not in process memory.** With in-process breakers, each replica has to discover an outage on its own, and N replicas keep sending N times the traffic to a failing provider. With shared state, one replica's failures take the provider out of rotation for all of them. In the half-open state, `SET NX` makes sure exactly one probe request goes through cluster-wide.

**Errors are classified before failover.** Upstream 5xx, 429, timeouts, connection errors and 401/403/404 (a provider-side problem such as a bad key or unknown model) trigger failover and count against the circuit breaker. A 400, 413 or 422 means the request itself is bad: it goes straight back to the client and is not counted, because otherwise one bad client could trip a circuit for everyone.

**Failover tries the next provider instead of retrying the same one.** Each target is tried once. Retrying a provider that is overloaded adds load at the worst moment. The SDK clients are built with `max_retries=0` so retries don't multiply behind the gateway's back.

**The cache is conservative.** By default only `temperature == 0` requests are cached, because sampled output is meant to vary. Cache keys are scoped per API key (set `CACHE_SCOPE=global` to share across keys). Truncated (`length`) and filtered responses are never cached.

**Accounting stays off the hot path.** Usage rows are written to Postgres after the response is sent. The budget check reads one Redis counter. If that counter disappears (a new month, or Redis was flushed), it is rebuilt from Postgres, which remains the source of truth.

**API keys are stored hashed.** Only the SHA-256 hash and a short prefix are stored. Lookups are cached in Redis for 60 seconds, and invalid keys are cached for 30 seconds so a flood of bad keys can't hammer Postgres. Revoking a key deletes its cache entry, so the revocation takes effect immediately.

**Each container runs one worker.** The gateway scales by adding containers behind the load balancer. This keeps the Prometheus metrics correct without multiprocess mode, and it matches how the app runs on Kubernetes, ECS or Render.

---

## Load testing

```bash
make up
make loadtest                 # ramps to 300 req/s through nginx, 50% cacheable traffic
make loadtest-ratelimit       # 600 rpm key hammered at 50 req/s across 3 replicas
```

Watch the Grafana dashboard while it runs. Tunables: `PEAK_RPS`, `CACHE_RATIO`, `MODEL`, `MOCK_LATENCY_MS`. To test failover under load, run this mid-test:

```bash
curl -X POST localhost:8000/admin/providers/mock-primary/chaos \
  -H 'Authorization: Bearer dev-admin-token' -H 'Content-Type: application/json' \
  -d '{"failure_rate": 0.5}'
```

### Results

_Fill this in from your own run (k6 summary and Grafana). Record the machine and settings with the numbers._

| Scenario | Throughput | p50 | p95 | p99 | Errors | Notes |
|---|---|---|---|---|---|---|
| Mock upstream at 60 ms, 50% cacheable, 3 replicas | | | | | | |
| Same, with `mock-primary` at 50% failure | | | | | | failover rate: |
| Rate-limit accuracy (600 rpm, 50 rps, 60 s) | admitted: | | | | | expected ≈ 1200 |

---

## Deploy

**Render (free tier, one click):** push this repo to GitHub, then in Render choose **New → Blueprint** and select the repo. [render.yaml](render.yaml) creates the web service, Postgres and Redis (Key Value) and generates `ADMIN_TOKEN`. Add `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` in the dashboard if you have them.

Then point the load test at the deployment:

```bash
k6 run -e BASE_URL=https://<your-app>.onrender.com -e ADMIN_TOKEN=<token> -e PEAK_RPS=50 loadtest/gateway.js
```

The image runs anywhere that provides `DATABASE_URL` and `REDIS_URL` (Fly.io, Railway, ECS, Kubernetes). `postgres://` URLs are converted to the asyncpg driver automatically.

---

## Project layout

```
app/
  main.py               app factory, middleware (request ID, access log, metrics), health
  api.py                /v1/chat/completions, /v1/models, /v1/usage
  admin.py              key management, circuit and chaos controls
  router.py             routes.yaml loading, failover loop, cost calculation
  ratelimit.py          Redis Lua token bucket
  circuit_breaker.py    Redis-backed closed / open / half-open breaker
  cache.py              exact-match response cache
  usage.py              async usage logging, budgets, usage summaries
  auth.py               hashed API keys with Redis lookup cache
  providers/            OpenAI, Anthropic (format translation), Mock
config/routes.yaml      providers, aliases, failover order, prices
deploy/                 nginx, Prometheus, Grafana (provisioned dashboard)
loadtest/               k6 scripts
tests/                  unit + end-to-end tests
```

## Roadmap

- Streaming (`stream: true`) with SSE pass-through and token accounting on stream end
- Semantic cache (embedding similarity) next to the exact-match cache
- Token-per-minute limits next to request-per-minute limits
- Latency- and cost-aware routing (pick the cheapest healthy target under an SLO)
- Alembic migrations, and batched usage inserts at high throughput
- OpenTelemetry traces across gateway → provider
