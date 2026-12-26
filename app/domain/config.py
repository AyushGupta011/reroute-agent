"""Domain-level runtime configuration values."""

from dataclasses import dataclass

from app.domain.errors import ValidationError


@dataclass(frozen=True, slots=True)
class AppConfig:
    app_env: str = "development"
    demo_mode: bool = True
    flight_provider: str = "fake"
    flight_status_provider: str = "fake"
    bus_provider: str = "fake"
    approval_ttl_seconds: int = 600
    provider_timeout_seconds: int = 10
    stale_booking_threshold_seconds: int = 60
    lease_ttl_seconds: int = 60
    max_status_checks: int = 3
    max_payment_settlement_attempts: int = 3

    def __post_init__(self) -> None:
        if self.approval_ttl_seconds <= 0:
            raise ValidationError("approval_ttl_seconds must be positive")
        if self.provider_timeout_seconds <= 0:
            raise ValidationError("provider_timeout_seconds must be positive")
        if self.stale_booking_threshold_seconds <= 0:
            raise ValidationError("stale_booking_threshold_seconds must be positive")
        if self.lease_ttl_seconds <= 0:
            raise ValidationError("lease_ttl_seconds must be positive")
        if self.lease_ttl_seconds <= self.provider_timeout_seconds:
            raise ValidationError(
                "lease_ttl_seconds must exceed provider_timeout_seconds "
                f"({self.lease_ttl_seconds} <= {self.provider_timeout_seconds})"
            )
        if self.stale_booking_threshold_seconds <= self.provider_timeout_seconds:
            raise ValidationError(
                "stale_booking_threshold_seconds must exceed provider_timeout_seconds "
                f"({self.stale_booking_threshold_seconds} <= {self.provider_timeout_seconds})"
            )
        if self.max_status_checks < 1:
            raise ValidationError("max_status_checks must be at least 1")
        if self.max_payment_settlement_attempts < 1:
            raise ValidationError("max_payment_settlement_attempts must be at least 1")
        object.__setattr__(self, "flight_provider", self.flight_provider.strip().lower())
        object.__setattr__(
            self, "flight_status_provider", self.flight_status_provider.strip().lower()
        )
        object.__setattr__(self, "bus_provider", self.bus_provider.strip().lower())
