"""Application settings loaded from environment variables (.env)."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.config import AppConfig


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    demo_mode: bool = True
    log_level: str = "INFO"

    flight_provider: str = "fake"
    flight_status_provider: str = "fake"
    bus_provider: str = "fake"

    approval_ttl_seconds: int = Field(default=600, gt=0)
    stale_booking_threshold_seconds: int = Field(default=60, gt=0)
    lease_ttl_seconds: int = Field(default=60, gt=0)
    max_unknown_status_checks: int = Field(default=3, ge=1)
    max_payment_settlement_attempts: int = Field(default=3, ge=1)

    database_url: str = "postgresql+psycopg://travel:travel@localhost:5432/travel_recovery"
    redis_url: str = "redis://localhost:6379/0"
    redis_queue_key: str = "travel:jobs"

    webhook_hmac_secret: str = "dev-webhook-secret-change-me"
    session_secret: str = "dev-session-secret-change-me"
    rate_limit_requests_per_minute: int = Field(default=60, gt=0)

    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"

    def to_domain_config(self) -> AppConfig:
        return AppConfig(
            app_env=self.app_env,
            demo_mode=self.demo_mode,
            flight_provider=self.flight_provider,
            flight_status_provider=self.flight_status_provider,
            bus_provider=self.bus_provider,
            approval_ttl_seconds=self.approval_ttl_seconds,
            stale_booking_threshold_seconds=self.stale_booking_threshold_seconds,
            lease_ttl_seconds=self.lease_ttl_seconds,
            max_status_checks=self.max_unknown_status_checks,
            max_payment_settlement_attempts=self.max_payment_settlement_attempts,
        )
