import fakeredis
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app

ADMIN = {"Authorization": "Bearer test-admin"}

TEST_ROUTES = """
providers:
  primary: { type: mock, latency_ms: 0, jitter_ms: 0 }
  backup:  { type: mock, latency_ms: 0, jitter_ms: 0 }
routes:
  m:
    - { provider: primary, model: p-model, input_price: 1.0, output_price: 2.0 }
    - { provider: backup,  model: b-model, input_price: 0.5, output_price: 1.0 }
  solo:
    - { provider: primary, model: p-model }
"""


@pytest.fixture
async def gateway(tmp_path):
    routes = tmp_path / "routes.yaml"
    routes.write_text(TEST_ROUTES)
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        routes_file=str(routes),
        admin_token="test-admin",
        cb_failure_threshold=3,
        cb_window_s=60,
        cb_cooldown_s=60,
        log_level="WARNING",
    )
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    app = create_app(settings, redis)
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield app, client


async def make_key(client, **overrides) -> dict:
    body = {"name": "test", "rpm_limit": 1000, **overrides}
    resp = await client.post("/admin/keys", json=body, headers=ADMIN)
    assert resp.status_code == 201, resp.text
    return resp.json()


def auth(key: dict) -> dict:
    return {"Authorization": f"Bearer {key['key']}"}


def chat_body(model: str = "m", content: str = "hello there", **extra) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": content}], **extra}
