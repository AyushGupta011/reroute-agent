"""Domain entities and value objects."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any

from app.domain.errors import ValidationError
from app.domain.money import Money
from app.domain.states import BookingState, validate_transition
from app.domain.time_utils import ensure_utc


class TravelMode(StrEnum):
    FLIGHT = "FLIGHT"
    BUS = "BUS"


class ApprovalChannel(StrEnum):
    TELEGRAM = "TELEGRAM"
    DEMO_WEB = "DEMO_WEB"


class PaymentStatus(StrEnum):
    NONE = "NONE"
    HELD = "HELD"
    CAPTURED = "CAPTURED"
    RELEASED = "RELEASED"
    REFUNDED = "REFUNDED"


@dataclass(frozen=True, slots=True)
class Trip:
    trip_id: str
    flight_number: str
    flight_date: date
    origin: str
    destination: str
    scheduled_arrival_utc: datetime
    user_id: str
    passenger_name: str = "Demo Traveler"
    linked_telegram_user_id: str | None = None
    is_demo: bool = False
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not self.trip_id.strip():
            raise ValidationError("trip_id must not be empty")
        flight = self.flight_number.strip().upper()
        if not flight:
            raise ValidationError("flight_number must not be empty")
        origin = self.origin.strip().upper()
        dest = self.destination.strip().upper()
        if not origin or not dest:
            raise ValidationError("origin and destination must not be empty")
        if origin == dest:
            raise ValidationError("origin and destination must differ")
        if not self.user_id.strip():
            raise ValidationError("user_id must not be empty")
        object.__setattr__(self, "flight_number", flight)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "destination", dest)
        object.__setattr__(
            self,
            "scheduled_arrival_utc",
            ensure_utc(self.scheduled_arrival_utc, field_name="scheduled_arrival_utc"),
        )


@dataclass(frozen=True, slots=True)
class UserRules:
    max_price: Money
    latest_arrival_utc: datetime
    allowed_modes: frozenset[TravelMode] = field(
        default_factory=lambda: frozenset({TravelMode.FLIGHT, TravelMode.BUS})
    )
    buffer_minutes: int = 30

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "latest_arrival_utc",
            ensure_utc(self.latest_arrival_utc, field_name="latest_arrival_utc"),
        )
        object.__setattr__(self, "allowed_modes", frozenset(self.allowed_modes))
        if not self.allowed_modes:
            raise ValidationError("allowed_modes must contain at least one mode")
        if self.buffer_minutes < 0:
            raise ValidationError("buffer_minutes must be non-negative")


@dataclass(frozen=True, slots=True)
class DisruptionEvent:
    """Incoming cancellation signal from a flight-status provider or webhook."""

    event_id: str
    trip_id: str
    flight_number: str
    flight_date: date
    status: str
    occurred_at_utc: datetime
    reason: str = "Flight cancelled"

    def __post_init__(self) -> None:
        if not self.event_id.strip():
            raise ValidationError("event_id must not be empty")
        if not self.trip_id.strip():
            raise ValidationError("trip_id must not be empty")
        object.__setattr__(self, "flight_number", self.flight_number.strip().upper())
        object.__setattr__(self, "status", self.status.strip().upper())
        object.__setattr__(
            self,
            "occurred_at_utc",
            ensure_utc(self.occurred_at_utc, field_name="occurred_at_utc"),
        )


@dataclass(frozen=True, slots=True)
class Disruption:
    disruption_id: str
    trip_id: str
    flight_number: str
    flight_date: date
    event_id: str
    reason: str
    detected_at_utc: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "flight_number", self.flight_number.strip().upper())
        object.__setattr__(
            self,
            "detected_at_utc",
            ensure_utc(self.detected_at_utc, field_name="detected_at_utc"),
        )

    @property
    def natural_key(self) -> tuple[str, str, date]:
        return (self.trip_id, self.flight_number, self.flight_date)


@dataclass(frozen=True, slots=True)
class Option:
    option_id: str
    provider: str
    mode: TravelMode
    carrier: str
    service_code: str
    origin: str
    destination: str
    departure_utc: datetime
    arrival_utc: datetime
    price: Money
    seats_available: int
    transfers: int = 0
    transfer_to_origin_minutes: int = 0
    transfer_from_dest_minutes: int = 0

    def __post_init__(self) -> None:
        dep = ensure_utc(self.departure_utc, field_name="departure_utc")
        arr = ensure_utc(self.arrival_utc, field_name="arrival_utc")
        if arr <= dep:
            raise ValidationError("arrival_utc must be after departure_utc")
        if self.transfers < 0:
            raise ValidationError("transfers must be non-negative")
        if self.transfer_to_origin_minutes < 0 or self.transfer_from_dest_minutes < 0:
            raise ValidationError("transfer minutes must be non-negative")
        if self.seats_available < 0:
            raise ValidationError("seats_available must be non-negative")
        object.__setattr__(self, "origin", self.origin.strip().upper())
        object.__setattr__(self, "destination", self.destination.strip().upper())
        object.__setattr__(self, "departure_utc", dep)
        object.__setattr__(self, "arrival_utc", arr)

    def earliest_leave_utc(self) -> datetime:
        return self.departure_utc - timedelta(minutes=self.transfer_to_origin_minutes)

    def door_to_door_arrival_utc(self, buffer_minutes: int) -> datetime:
        if buffer_minutes < 0:
            raise ValidationError("buffer_minutes must be non-negative")
        return self.arrival_utc + timedelta(
            minutes=self.transfer_from_dest_minutes + buffer_minutes
        )


@dataclass(frozen=True, slots=True)
class AuditEvent:
    event_id: str
    trip_id: str
    disruption_id: str
    booking_id: str | None
    event_type: str
    from_state: BookingState | None
    to_state: BookingState | None
    actor: str
    occurred_at_utc: datetime
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "occurred_at_utc",
            ensure_utc(self.occurred_at_utc, field_name="occurred_at_utc"),
        )


@dataclass(frozen=True, slots=True)
class Booking:
    booking_id: str
    disruption_id: str
    trip_id: str
    user_id: str
    state: BookingState
    idempotency_key: str
    created_at_utc: datetime
    updated_at_utc: datetime
    available_options: tuple[Option, ...] = ()
    selected_option: Option | None = None
    provider_name: str | None = None
    quoted_price: Money | None = None
    approval_expires_at_utc: datetime | None = None
    approval_channel: ApprovalChannel | None = None
    approved_at_utc: datetime | None = None
    approved_by: str | None = None
    payment_status: PaymentStatus = PaymentStatus.NONE
    payment_ref: str | None = None
    payment_hold_ref: str | None = None
    payment_capture_ref: str | None = None
    payment_release_ref: str | None = None
    payment_refund_ref: str | None = None
    booking_started_at_utc: datetime | None = None
    provider_booking_ref: str | None = None
    status_check_attempts: int = 0
    max_status_checks: int = 3
    payment_settlement_attempts: int = 0
    max_payment_settlement_attempts: int = 3
    manual_review_required: bool = False
    last_error: str | None = None
    explanation: str | None = None
    attempt_number: int = 1
    previous_booking_id: str | None = None
    lease_owner: str | None = None
    lease_expires_at_utc: datetime | None = None
    version: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "created_at_utc", ensure_utc(self.created_at_utc))
        object.__setattr__(self, "updated_at_utc", ensure_utc(self.updated_at_utc))
        if self.approval_expires_at_utc is not None:
            object.__setattr__(
                self, "approval_expires_at_utc", ensure_utc(self.approval_expires_at_utc)
            )
        if self.approved_at_utc is not None:
            object.__setattr__(self, "approved_at_utc", ensure_utc(self.approved_at_utc))
        if self.booking_started_at_utc is not None:
            object.__setattr__(
                self, "booking_started_at_utc", ensure_utc(self.booking_started_at_utc)
            )
        if self.lease_expires_at_utc is not None:
            object.__setattr__(
                self, "lease_expires_at_utc", ensure_utc(self.lease_expires_at_utc)
            )
        if self.max_status_checks < 1:
            raise ValidationError("max_status_checks must be at least 1")
        if self.status_check_attempts < 0:
            raise ValidationError("status_check_attempts must be non-negative")
        if self.max_payment_settlement_attempts < 1:
            raise ValidationError("max_payment_settlement_attempts must be at least 1")
        if self.payment_settlement_attempts < 0:
            raise ValidationError("payment_settlement_attempts must be non-negative")
        if self.attempt_number < 1:
            raise ValidationError("attempt_number must be at least 1")

    def has_active_lease(self, now_utc: datetime) -> bool:
        return (
            self.lease_owner is not None
            and self.lease_expires_at_utc is not None
            and self.lease_expires_at_utc > ensure_utc(now_utc)
        )

    def transition(self, target: BookingState, *, now_utc: datetime, **updates: Any) -> Booking:
        """Return a new Booking in target state after validating the transition."""
        validate_transition(self.state, target)
        return replace(
            self,
            state=target,
            updated_at_utc=ensure_utc(now_utc),
            version=self.version + 1,
            **updates,
        )

    def with_update(self, *, now_utc: datetime, **updates: Any) -> Booking:
        """Return a new Booking updated within the same state."""
        return replace(
            self,
            updated_at_utc=ensure_utc(now_utc),
            version=self.version + 1,
            **updates,
        )


@dataclass(frozen=True, slots=True)
class PreferencePatch:
    """Parsed user rule updates from natural language (LLM or fallback)."""

    raw_text: str
    source: str
    max_price: Money | None = None
    latest_arrival_utc: datetime | None = None
    allowed_modes: frozenset[TravelMode] | None = None
    buffer_minutes: int | None = None

    def apply_to(self, rules: UserRules) -> UserRules:
        return UserRules(
            max_price=self.max_price if self.max_price is not None else rules.max_price,
            latest_arrival_utc=(
                self.latest_arrival_utc
                if self.latest_arrival_utc is not None
                else rules.latest_arrival_utc
            ),
            allowed_modes=(
                self.allowed_modes if self.allowed_modes is not None else rules.allowed_modes
            ),
            buffer_minutes=(
                self.buffer_minutes if self.buffer_minutes is not None else rules.buffer_minutes
            ),
        )
