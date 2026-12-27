"""Application settings loaded from environment variables (.env) with fail-fast validation."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.domain.config import AppConfig
from app.domain.errors import ProviderConfigError, ValidationError

_PLACEHOLDER_SECRETS = frozenset({
    "",
    "dev-webhook-secret-change-me",
    "dev-session-secret-change-me",
    "replace-with-long-random-secret",
})
_SUPPORTED_FLIGHT_PROVIDERS = frozenset({"fake", "mock_airline"})
_SUPPORTED_STATUS_PROVIDERS = frozenset({"fake", "aeroapi"})
_SUPPORTED_BUS_PROVIDERS = frozenset({"fake"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    demo_mode: bool = True
    log_level: str = "INFO"

    # fake | mock_airline (duffel_test intentionally skipped in this build)
    flight_provider: str = "fake"
    flight_status_provider: str = "fake"
    bus_provider: str = "fake"

    approval_ttl_seconds: int = Field(default=600, gt=0)
    # Must be strictly less than lease_ttl_seconds and stale_booking_threshold_seconds.
    provider_timeout_seconds: int = Field(default=130, gt=0)
    stale_booking_threshold_seconds: int = Field(default=180, gt=0)
    lease_ttl_seconds: int = Field(default=180, gt=0)
    max_unknown_status_checks: int = Field(default=3, ge=1)
    max_payment_settlement_attempts: int = Field(default=3, ge=1)

    database_url: str = "postgresql+psycopg://travel:travel@localhost:5433/travel_recovery"
    redis_url: str = "redis://localhost:6379/0"
    redis_queue_key: str = "travel:jobs"

    mock_airline_base_url: str = "http://localhost:8090"
    mock_airline_admin_enabled: bool = False

    webhook_hmac_secret: str = "dev-webhook-secret-change-me"
    session_secret: str = "dev-session-secret-change-me"
    rate_limit_requests_per_minute: int = Field(default=60, gt=0)
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"

    telegram_bot_token: str = ""
    telegram_poll_timeout_seconds: int = Field(default=25, gt=0)

    aeroapi_api_key: str = ""
    aeroapi_poll_interval_seconds: int = Field(default=300, gt=0)

    def parsed_cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def validate_fail_fast(self) -> AppConfig:
        """Fail fast at startup on unsafe or unsupported configuration."""
        fp = self.flight_provider.strip().lower()
        sp = self.flight_status_provider.strip().lower()
        bp = self.bus_provider.strip().lower()

        if fp == "duffel_test":
            raise ProviderConfigError(
                "Duffel adapter is skipped in this build (use 'fake' or 'mock_airline'); "
                "any future Duffel adapter must require a duffel_test_ token"
            )
        if fp not in _SUPPORTED_FLIGHT_PROVIDERS:
            raise ProviderConfigError(
                f"Unsupported FLIGHT_PROVIDER={self.flight_provider!r}; "
                f"expected one of {sorted(_SUPPORTED_FLIGHT_PROVIDERS)}"
            )
        if bp not in _SUPPORTED_BUS_PROVIDERS:
            raise ProviderConfigError(
                f"Unsupported BUS_PROVIDER={self.bus_provider!r}; buses are mock only ('fake')"
            )
        if sp not in _SUPPORTED_STATUS_PROVIDERS:
            raise ProviderConfigError(
                f"Unsupported FLIGHT_STATUS_PROVIDER={self.flight_status_provider!r}; "
                f"expected one of {sorted(_SUPPORTED_STATUS_PROVIDERS)}"
            )
        if sp == "aeroapi" and not self.aeroapi_api_key.strip():
            raise ProviderConfigError(
                "FLIGHT_STATUS_PROVIDER=aeroapi requires a non-empty AEROAPI_API_KEY"
            )

        origins = self.parsed_cors_origins()
        if "*" in origins:
            raise ValidationError(
                "CORS_ORIGINS must not contain '*' when credentials/cookies are enabled"
            )

        if self.app_env.strip().lower() == "production":
            for label, secret in (
                ("WEBHOOK_HMAC_SECRET", self.webhook_hmac_secret.strip()),
                ("SESSION_SECRET", self.session_secret.strip()),
            ):
                if secret in _PLACEHOLDER_SECRETS or len(secret) < 16:
                    raise ValidationError(
                        f"{label} must be a non-placeholder secret of at least 16 characters "
                        "in production"
                    )
            if self.mock_airline_admin_enabled:
                raise ValidationError(
                    "MOCK_AIRLINE_ADMIN_ENABLED must be false in production"
                )

        return self.to_domain_config()

    def to_domain_config(self) -> AppConfig:
        return AppConfig(
            app_env=self.app_env,
            demo_mode=self.demo_mode,
            flight_provider=self.flight_provider,
            flight_status_provider=self.flight_status_provider,
            bus_provider=self.bus_provider,
            approval_ttl_seconds=self.approval_ttl_seconds,
            provider_timeout_seconds=self.provider_timeout_seconds,
            stale_booking_threshold_seconds=self.stale_booking_threshold_seconds,
            lease_ttl_seconds=self.lease_ttl_seconds,
            max_status_checks=self.max_unknown_status_checks,
            max_payment_settlement_attempts=self.max_payment_settlement_attempts,
        )
