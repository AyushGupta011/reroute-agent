"""SQLAlchemy 2.0 ORM models for Postgres persistence, outbox, callbacks, and payments."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TripRow(Base):
    __tablename__ = "trips"

    trip_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    flight_number: Mapped[str] = mapped_column(String(32), nullable=False)
    flight_date: Mapped[date] = mapped_column(Date, nullable=False)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    destination: Mapped[str] = mapped_column(String(16), nullable=False)
    scheduled_arrival_utc: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    passenger_name: Mapped[str] = mapped_column(String(128), nullable=False)
    linked_telegram_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    session_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)

    max_price_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    max_price_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    latest_arrival_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    allowed_modes_json: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    buffer_minutes: Mapped[int] = mapped_column(Integer, nullable=False)

    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProcessedEventRow(Base):
    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    trip_id: Mapped[str] = mapped_column(String(64), nullable=False)
    processed_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DisruptionRow(Base):
    __tablename__ = "disruptions"
    __table_args__ = (
        UniqueConstraint("event_id", name="uq_disruptions_event_id"),
        UniqueConstraint(
            "trip_id",
            "flight_number",
            "flight_date",
            name="uq_disruptions_trip_flight_date",
        ),
    )

    disruption_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trip_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("trips.trip_id", ondelete="CASCADE"), nullable=False, index=True
    )
    flight_number: Mapped[str] = mapped_column(String(32), nullable=False)
    flight_date: Mapped[date] = mapped_column(Date, nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    detected_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BookingRow(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_bookings_idempotency_key"),
        UniqueConstraint(
            "disruption_id",
            "attempt_number",
            name="uq_bookings_disruption_attempt",
        ),
        Index(
            "uq_one_active_booking_per_disruption",
            "disruption_id",
            unique=True,
            postgresql_where=text(
                "state IN ('DETECTED', 'SEARCHED', 'APPROVED', "
                "'PAYMENT_HELD', 'BOOKING', 'UNKNOWN')"
            ),
        ),
    )

    booking_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    disruption_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("disruptions.disruption_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    trip_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("trips.trip_id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False)

    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    previous_booking_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    available_options_json: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    selected_option_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    provider_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quoted_price_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    quoted_price_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)

    approval_expires_at_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approval_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approved_at_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    approved_by: Mapped[str | None] = mapped_column(String(128), nullable=True)

    payment_status: Mapped[str] = mapped_column(String(32), nullable=False, default="NONE")
    payment_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payment_hold_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    payment_capture_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    payment_release_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)
    payment_refund_ref: Mapped[str | None] = mapped_column(String(160), nullable=True)

    booking_started_at_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    provider_booking_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)

    status_check_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_status_checks: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    payment_settlement_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_payment_settlement_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    manual_review_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)

    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuditEventRow(Base):
    __tablename__ = "audit_events"

    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=False), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    trip_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("trips.trip_id", ondelete="CASCADE"), nullable=False, index=True
    )
    disruption_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    booking_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    occurred_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OutboxEventRow(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_status_available", "status", "available_at_utc"),
    )

    outbox_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(String(160), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    locked_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    locked_until_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    published_at_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SimulatedPaymentRow(Base):
    __tablename__ = "simulated_payments"

    payment_ref: Mapped[str] = mapped_column(String(128), primary_key=True)
    hold_idempotency_key: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SimulatedPaymentOpRow(Base):
    __tablename__ = "simulated_payment_ops"

    operation: Mapped[str] = mapped_column(String(32), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    payment_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TelegramCallbackRow(Base):
    __tablename__ = "telegram_callbacks"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    booking_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("bookings.booking_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    booking_version: Mapped[int] = mapped_column(Integer, nullable=False)
    option_id: Mapped[str] = mapped_column(String(128), nullable=False)
    expected_telegram_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
