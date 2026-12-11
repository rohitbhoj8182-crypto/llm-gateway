"""End-to-end tests through the HTTP API, with mock providers, fakeredis and SQLite."""

from app.usage import drain_pending
from tests.conftest import ADMIN, auth, chat_body, make_key


async def test_requires_api_key(gateway):
    _, client = gateway
    resp = await client.post("/v1/chat/completions", json=chat_body())
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"

    resp = await client.post(
        "/v1/chat/completions", json=chat_body(), headers={"Authorization": "Bearer nope"}
    )
    assert resp.status_code == 401


async def test_admin_requires_admin_token(gateway):
    _, client = gateway
    resp = await client.post("/admin/keys", json={"name": "x"}, headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 403


async def test_chat_completion_success(gateway):
    _, client = gateway
    key = await make_key(client)
    resp = await client.post("/v1/chat/completions", json=chat_body(content="ping"), headers=auth(key))
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["object"] == "chat.completion"
    assert data["model"] == "m"
    assert "ping" in data["choices"][0]["message"]["content"]
    assert data["usage"]["total_tokens"] > 0
    assert resp.headers["x-gateway-provider"] == "primary"
    assert resp.headers["x-gateway-attempts"] == "1"
    assert resp.headers["x-cache"] == "BYPASS"
    assert float(resp.headers["x-gateway-cost-usd"]) > 0
    assert resp.headers["x-request-id"]


async def test_request_id_is_propagated(gateway):
    _, client = gateway
    resp = await client.get("/healthz", headers={"x-request-id": "trace-123"})
    assert resp.headers["x-request-id"] == "trace-123"


async def test_unknown_model_and_streaming_rejected(gateway):
    _, client = gateway
    key = await make_key(client)
    resp = await client.post("/v1/chat/completions", json=chat_body(model="nope"), headers=auth(key))
    assert resp.status_code == 404
    resp = await client.post("/v1/chat/completions", json=chat_body(stream=True), headers=auth(key))
    assert resp.status_code == 400


async def test_validation_error_shape(gateway):
    _, client = gateway
    key = await make_key(client)
    resp = await client.post(
        "/v1/chat/completions", json={"model": "m", "messages": []}, headers=auth(key)
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["type"] == "invalid_request_error"


async def test_list_models(gateway):
    _, client = gateway
    key = await make_key(client)
    resp = await client.get("/v1/models", headers=auth(key))
    ids = [m["id"] for m in resp.json()["data"]]
    assert ids == ["m", "solo"]


async def test_deterministic_requests_are_cached(gateway):
    _, client = gateway
    key = await make_key(client)
    body = chat_body(temperature=0)

    first = await client.post("/v1/chat/completions", json=body, headers=auth(key))
    second = await client.post("/v1/chat/completions", json=body, headers=auth(key))
    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT"
    assert first.json()["choices"] == second.json()["choices"]
    assert first.json()["id"] != second.json()["id"]

    # Non-deterministic requests skip the cache unless forced.
    hot = chat_body(temperature=0.7)
    assert (await client.post("/v1/chat/completions", json=hot, headers=auth(key))).headers["x-cache"] == "BYPASS"
    forced = {**auth(key), "x-gateway-cache": "force"}
    assert (await client.post("/v1/chat/completions", json=hot, headers=forced)).headers["x-cache"] == "MISS"
    assert (await client.post("/v1/chat/completions", json=hot, headers=forced)).headers["x-cache"] == "HIT"

    bypass = {**auth(key), "x-gateway-cache": "bypass"}
    assert (await client.post("/v1/chat/completions", json=body, headers=bypass)).headers["x-cache"] == "BYPASS"


async def test_cache_is_scoped_per_key(gateway):
    _, client = gateway
    a, b = await make_key(client, name="a"), await make_key(client, name="b")
    body = chat_body(temperature=0)
    await client.post("/v1/chat/completions", json=body, headers=auth(a))
    resp = await client.post("/v1/chat/completions", json=body, headers=auth(b))
    assert resp.headers["x-cache"] == "MISS"


async def test_rate_limit(gateway):
    _, client = gateway
    key = await make_key(client, rpm_limit=3)
    statuses = [
        (await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))).status_code
        for _ in range(4)
    ]
    assert statuses == [200, 200, 200, 429]
    resp = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    assert resp.json()["error"]["type"] == "rate_limit_error"
    assert int(resp.headers["retry-after"]) >= 1
    assert resp.headers["x-ratelimit-remaining-requests"] == "0"


async def test_failover_to_backup(gateway):
    _, client = gateway
    key = await make_key(client)
    await client.post("/admin/providers/primary/chaos", json={"failure_rate": 1.0}, headers=ADMIN)

    resp = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    assert resp.status_code == 200
    assert resp.headers["x-gateway-provider"] == "backup"
    assert resp.headers["x-gateway-provider-model"] == "b-model"
    assert resp.headers["x-gateway-attempts"] == "2"


async def test_circuit_breaker_opens_and_skips_provider(gateway):
    _, client = gateway
    key = await make_key(client)
    await client.post("/admin/providers/primary/chaos", json={"failure_rate": 1.0}, headers=ADMIN)

    for _ in range(3):  # threshold is 3
        resp = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
        assert resp.headers["x-gateway-attempts"] == "2"

    providers = (await client.get("/admin/providers", headers=ADMIN)).json()["data"]
    assert {p["name"]: p["circuit"] for p in providers}["primary"] == "open"

    # Open circuit: primary is skipped without being called.
    resp = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    assert resp.headers["x-gateway-provider"] == "backup"
    assert resp.headers["x-gateway-attempts"] == "1"

    # Reset closes it again.
    await client.post("/admin/providers/primary/reset", headers=ADMIN)
    resp = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    assert resp.headers["x-gateway-provider"] == "primary"


async def test_all_targets_failing_returns_503(gateway):
    _, client = gateway
    key = await make_key(client)
    await client.post("/admin/providers/primary/chaos", json={"failure_rate": 1.0}, headers=ADMIN)
    resp = await client.post("/v1/chat/completions", json=chat_body(model="solo"), headers=auth(key))
    assert resp.status_code == 503
    assert resp.json()["error"]["type"] == "upstream_unavailable"


async def test_monthly_budget_enforced(gateway):
    _, client = gateway
    key = await make_key(client, monthly_budget_usd=0.000001)
    first = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    assert first.status_code == 200
    await drain_pending()
    second = await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    assert second.status_code == 402
    assert second.json()["error"]["type"] == "budget_exceeded"


async def test_usage_summary(gateway):
    _, client = gateway
    key = await make_key(client)
    body = chat_body(temperature=0)
    for _ in range(3):
        await client.post("/v1/chat/completions", json=body, headers=auth(key))
    await drain_pending()

    usage = (await client.get("/v1/usage", headers=auth(key))).json()
    assert usage["total_requests"] == 3
    (m,) = usage["by_model"]
    assert m["model"] == "m"
    assert m["cache_hits"] == 2
    assert m["prompt_tokens"] > 0
    assert usage["total_cost_usd"] > 0
    # Cache hits cost nothing, so total cost equals the one upstream call.
    assert usage["month_to_date_cost_usd"] == usage["total_cost_usd"]


async def test_revoked_key_rejected_immediately(gateway):
    _, client = gateway
    key = await make_key(client)
    assert (await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))).status_code == 200
    await client.delete(f"/admin/keys/{key['id']}", headers=ADMIN)
    assert (await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))).status_code == 401


async def test_keys_listing_hides_secret(gateway):
    _, client = gateway
    await make_key(client)
    listed = (await client.get("/admin/keys", headers=ADMIN)).json()["data"]
    assert "key" not in listed[0] and listed[0]["key_prefix"].startswith("gw_")


async def test_health_and_metrics(gateway):
    _, client = gateway
    assert (await client.get("/healthz")).status_code == 200
    ready = await client.get("/readyz")
    assert ready.status_code == 200 and ready.json()["database"] == "ok"

    key = await make_key(client)
    await client.post("/v1/chat/completions", json=chat_body(), headers=auth(key))
    text = (await client.get("/metrics")).text
    assert "gateway_chat_requests_total" in text
    assert 'route="/v1/chat/completions"' in text
