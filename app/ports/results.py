"""Shared port result dataclasses and enums."""

from dataclasses import dataclass
from enum import StrEnum

from app.domain.models import Option, PaymentStatus


class BookingOutcome(StrEnum):
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class LookupStatus(StrEnum):
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    STILL_UNKNOWN = "STILL_UNKNOWN"


@dataclass(frozen=True, slots=True)
class OfferRecheckResult:
    available: bool
    option: Option | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class BookingAttemptResult:
    outcome: BookingOutcome
    provider_booking_ref: str | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class BookingLookupResult:
    status: LookupStatus
    provider_booking_ref: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class PaymentResult:
    success: bool
    status: PaymentStatus
    payment_ref: str | None = None
    error_message: str | None = None
