from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration comes from environment variables (or a local .env file)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://gateway:gateway@localhost:5432/gateway"
    redis_url: str = "redis://localhost:6379/0"
    admin_token: str = "dev-admin-token"
    routes_file: str = "config/routes.yaml"

    # Upstream credentials. A provider whose key is missing is disabled at startup.
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None

    # Routing
    provider_timeout_s: float = 30.0
    max_attempts: int = 3  # upper bound on providers tried for one request

    # Caching
    cache_ttl_s: int = 3600
    cache_scope: str = "key"  # "key" = per API key, "global" = shared across keys

    # Rate limiting (default for new keys; each key stores its own limit)
    default_rpm: int = 60

    # Circuit breaker
    cb_failure_threshold: int = 5
    cb_window_s: int = 30
    cb_cooldown_s: int = 20

    log_level: str = "INFO"

    @field_validator("database_url")
    @classmethod
    def _use_asyncpg(cls, v: str) -> str:
        # Hosting platforms hand out postgres:// URLs; SQLAlchemy async needs the asyncpg driver.
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            v = "postgresql+asyncpg://" + v[len("postgresql://"):]
        # asyncpg does not understand libpq's sslmode parameter.
        return v.replace("sslmode=require", "ssl=require")


@lru_cache
def get_settings() -> Settings:
    return Settings()
