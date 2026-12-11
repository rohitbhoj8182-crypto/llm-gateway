.PHONY: install test run up down logs demo loadtest loadtest-ratelimit

install:            ## local venv with dev dependencies
	python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

test:               ## unit + integration tests (no services needed)
	.venv/bin/python -m pytest -q

up:                 ## full stack: 3 replicas + nginx + postgres + redis + prometheus + grafana
	docker compose up -d --build

down:
	docker compose down -v

logs:
	docker compose logs -f gateway

demo:               ## walk through caching, failover, circuit breaker, rate limits, usage
	./scripts/demo.sh

loadtest:           ## k6 throughput/latency test through nginx
	docker compose run --rm k6

loadtest-ratelimit: ## k6 check that the rate limit holds across replicas
	docker compose run --rm k6 run /scripts/ratelimit.js
