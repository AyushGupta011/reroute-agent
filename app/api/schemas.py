"""Pydantic request and public response schemas (internal fields hidden)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class UserRulesIn(BaseModel):
    max_price_amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    max_price_currency: str = Field(default="INR", min_length=3, max_length=3)
    latest_arrival_utc: datetime
    allowed_modes: list[Literal["FLIGHT", "BUS"]] = Field(
        default_factory=lambda: ["FLIGHT", "BUS"], min_length=1
    )
    buffer_minutes: int = Field(default=30, ge=0, le=360)

    @field_validator("max_price_currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        code = value.strip().upper()
        if len(code) != 3 or not code.isascii() or not code.isalpha():
            raise ValueError("Currency must be a 3-letter ISO code")
        return code

    @field_validator("latest_arrival_utc")
    @classmethod
    def require_tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("latest_arrival_utc must include timezone offset")
        return value


class CreateTripRequest(BaseModel):
    flight_number: str = Field(min_length=2, max_length=32)
    flight_date: date
    origin: str = Field(min_length=3, max_length=16)
    destination: str = Field(min_length=3, max_length=16)
    scheduled_arrival_utc: datetime
    user_id: str = Field(min_length=1, max_length=64)
    passenger_name: str = Field(default="Demo Traveler", min_length=1, max_length=128)
    linked_telegram_user_id: str | None = Field(default=None, max_length=64)
    is_demo: bool = False
    rules: UserRulesIn

    @field_validator("scheduled_arrival_utc")
    @classmethod
    def require_tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled_arrival_utc must include timezone offset")
        return value


class OptionOut(BaseModel):
    option_id: str
    provider: str
    is_mock: bool
    provider_label: str
    mode: str
    carrier: str
    service_code: str
    origin: str
    destination: str
    departure_utc: str
    departure_ist: str
    arrival_utc: str
    arrival_ist: str
    door_to_door_arrival_utc: str
    door_to_door_arrival_ist: str
    price_amount: str
    price_currency: str
    seats_available: int
    transfers: int
    transfer_to_origin_minutes: int
    transfer_from_dest_minutes: int


class BookingOut(BaseModel):
    """Public booking summary — omits idempotency keys, leases, versions, and raw errors."""

    booking_id: str
    disruption_id: str
    state: str
    attempt_number: int
    payment_status: str
    needs_review: bool
    selected_option_id: str | None
    approval_expires_at_utc: str | None
    approval_expires_at_ist: str | None
    provider_booking_ref: str | None
    explanation: str | None
    status_message: str | None
    can_retry: bool
    available_options: list[OptionOut]


class TripOut(BaseModel):
    trip_id: str
    flight_number: str
    flight_date: str
    origin: str
    destination: str
    scheduled_arrival_utc: str
    scheduled_arrival_ist: str
    is_demo: bool
    flight_provider: str
    bus_provider: str
    data_source_notice: str
    rules: dict[str, Any]
    bookings: list[BookingOut]


class DemoTripListOut(BaseModel):
    demo_mode: bool
    web_approval_allowed: bool
    flight_provider: str
    bus_provider: str
    data_source_notice: str
    trips: list[TripOut]


class TimelineEventOut(BaseModel):
    event_id: str
    disruption_id: str
    booking_id: str | None
    event_type: str
    from_state: str | None
    to_state: str | None
    actor: str
    occurred_at_utc: str
    occurred_at_ist: str
    details: dict[str, Any]


class TimelineOut(BaseModel):
    trip_id: str
    events: list[TimelineEventOut]


class FlightStatusWebhookRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=128)
    trip_id: str = Field(min_length=1, max_length=64)
    flight_number: str = Field(min_length=2, max_length=32)
    flight_date: date
    status: str = Field(min_length=1, max_length=32)
    occurred_at_utc: datetime
    reason: str = Field(default="Flight cancelled", max_length=500)

    @field_validator("occurred_at_utc")
    @classmethod
    def require_tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at_utc must include timezone offset")
        return value


class CancellationResponse(BaseModel):
    status: str
    disruption_id: str | None = None
    booking_id: str | None = None
    booking_state: str | None = None


class DemoCancelRequest(BaseModel):
    reason: str = Field(default="Demo simulated cancellation", max_length=500)


class DemoApproveRequest(BaseModel):
    option_id: str = Field(min_length=1, max_length=128)


class DemoApproveResponse(BaseModel):
    status: str
    booking_id: str
    booking_state: str
    payment_status: str
    provider_booking_ref: str | None = None
    message: str
