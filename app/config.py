"""Application settings loaded from environment variables and optional .env file."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for the Prior Authorization API and outbox worker."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database URLs (sync SQLAlchemy 2.x + psycopg v3)
    database_url: str = "postgresql+psycopg://oxbridge:oxbridge_dev@localhost:5432/oxbridge_pa"
    test_database_url: str = (
        "postgresql+psycopg://oxbridge:oxbridge_dev@localhost:5432/oxbridge_pa_test"
    )

    # Authentication (local HS256 JWT verifier; AWS production swaps in JWKS verifier)
    jwt_secret: str = "dev-only-oxbridge-local-hs256-secret-change-in-prod-32bytes"
    jwt_algorithm: str = "HS256"
    jwt_issuer: str = "oxbridge-identity"
    jwt_audience: str = "prior-auth-api"
    jwt_ttl_seconds: int = 86400

    # Prior authorization domain policy constants
    high_units_threshold: int = 30
    hard_units_cap: int = 999
    idempotency_ttl_hours: int = 24

    # Transactional outbox webhook dispatcher
    webhook_timeout_seconds: float = 5.0
    webhook_max_attempts: int = 5
    webhook_poll_interval_seconds: float = 2.0
    webhook_signing_secret: str = "dev-only-oxbridge-webhook-hmac-secret-change-in-prod"

    # Operational runtime settings
    log_level: str = "INFO"
    environment: str = "local"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached settings (call cache_clear() in tests when env vars change)."""
    return Settings()
