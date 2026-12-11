"""Unit tests for the building blocks: rate limiter, circuit breaker, provider adapters."""

import time
from types import SimpleNamespace

import fakeredis
import pytest

from app.circuit_breaker import CircuitBreaker
from app.providers.anthropic_provider import AnthropicProvider
from app.providers.base import classify_status
from app.ratelimit import RateLimiter
from app.router import Target, _expand_env
from app.schemas import ChatRequest


@pytest.fixture
def redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


async def test_token_bucket_allows_burst_then_blocks(redis):
    limiter = RateLimiter(redis)
    results = [await limiter.hit(key_id=1, rpm=5) for _ in range(6)]
    assert [r.allowed for r in results] == [True] * 5 + [False]
    assert results[4].remaining == 0
    assert results[5].retry_after_s >= 1


async def test_token_bucket_is_per_key(redis):
    limiter = RateLimiter(redis)
    for _ in range(2):
        await limiter.hit(key_id=1, rpm=2)
    assert not (await limiter.hit(key_id=1, rpm=2)).allowed
    assert (await limiter.hit(key_id=2, rpm=2)).allowed


async def test_circuit_breaker_lifecycle(redis):
    cb = CircuitBreaker(redis, threshold=2, window_s=60, cooldown_s=30)
    assert await cb.state("p") == "closed"

    await cb.record_failure("p")
    assert await cb.state("p") == "closed"
    await cb.record_failure("p")
    assert await cb.state("p") == "open"
    assert not await cb.allow("p")

    # Pretend the cooldown has passed: exactly one probe gets through.
    await redis.set("cb:p:open_until", str(time.time() - 1))
    assert await cb.state("p") == "half_open"
    assert await cb.allow("p")
    assert not await cb.allow("p")

    # A failed probe re-opens the circuit immediately.
    await cb.record_failure("p")
    assert await cb.state("p") == "open"

    # A successful probe closes it.
    await redis.set("cb:p:open_until", str(time.time() - 1))
    await redis.delete("cb:p:probe")
    assert await cb.allow("p")
    await cb.record_success("p")
    assert await cb.state("p") == "closed"


def test_failover_classification():
    assert classify_status(500) and classify_status(503) and classify_status(429)
    assert classify_status(401)  # bad upstream credentials: another provider may work
    assert not classify_status(400) and not classify_status(422)


def test_cost_calculation():
    t = Target("p", "m", input_price=2.0, output_price=10.0)
    assert t.cost(1_000_000, 0) == 2.0
    assert t.cost(500_000, 100_000) == pytest.approx(2.0)


def test_env_expansion(monkeypatch):
    monkeypatch.setenv("GW_TEST_VAR", "7")
    assert _expand_env("a: ${GW_TEST_VAR}") == "a: 7"
    assert _expand_env("b: ${GW_MISSING_VAR:-3}") == "b: 3"


async def test_anthropic_adapter_translates_request_and_response():
    provider = AnthropicProvider("anthropic", api_key="test", timeout_s=5)
    captured = {}

    async def fake_create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text="Hi "),
                SimpleNamespace(type="text", text="there"),
            ],
            stop_reason="max_tokens",
            usage=SimpleNamespace(input_tokens=12, output_tokens=3),
        )

    provider.client = SimpleNamespace(messages=SimpleNamespace(create=fake_create))
    req = ChatRequest(
        model="fast",
        temperature=0.2,
        stop="END",
        messages=[
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Hello"},
        ],
    )
    result = await provider.chat(req, "claude-haiku-5-5")

    assert captured["system"] == "Be brief."
    assert captured["messages"] == [{"role": "user", "content": "Hello"}]
    assert captured["stop_sequences"] == ["END"]
    assert captured["max_tokens"] == 4096
    assert "temperature" not in captured
    assert result.content == "Hi there"
    assert result.finish_reason == "length"
    assert (result.prompt_tokens, result.completion_tokens) == (12, 3)
