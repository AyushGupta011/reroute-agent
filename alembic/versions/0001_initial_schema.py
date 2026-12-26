"""Initial schema with partial unique active booking index and transactional outbox.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "trips",
        sa.Column("trip_id", sa.String(length=64), primary_key=True),
        sa.Column("flight_number", sa.String(length=32), nullable=False),
        sa.Column("flight_date", sa.Date(), nullable=False),
        sa.Column("origin", sa.String(length=16), nullable=False),
        sa.Column("destination", sa.String(length=16), nullable=False),
        sa.Column("scheduled_arrival_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("passenger_name", sa.String(length=128), nullable=False),
        sa.Column("linked_telegram_user_id", sa.String(length=64), nullable=True),
        sa.Column("is_demo", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("session_id", sa.String(length=128), nullable=True),
        sa.Column("max_price_amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("max_price_currency", sa.String(length=3), nullable=False),
        sa.Column("latest_arrival_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("allowed_modes_json", postgresql.JSONB(), nullable=False),
        sa.Column("buffer_minutes", sa.Integer(), nullable=False),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_trips_user_id", "trips", ["user_id"])
    op.create_index("ix_trips_session_id", "trips", ["session_id"])

    op.create_table(
        "processed_events",
        sa.Column("event_id", sa.String(length=128), primary_key=True),
        sa.Column("trip_id", sa.String(length=64), nullable=False),
        sa.Column("processed_at_utc", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "disruptions",
        sa.Column("disruption_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "trip_id",
            sa.String(length=64),
            sa.ForeignKey("trips.trip_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("flight_number", sa.String(length=32), nullable=False),
        sa.Column("flight_date", sa.Date(), nullable=False),
        sa.Column("event_id", sa.String(length=128), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("detected_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("event_id", name="uq_disruptions_event_id"),
        sa.UniqueConstraint(
            "trip_id",
            "flight_number",
            "flight_date",
            name="uq_disruptions_trip_flight_date",
        ),
    )
    op.create_index("ix_disruptions_trip_id", "disruptions", ["trip_id"])

    op.create_table(
        "bookings",
        sa.Column("booking_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "disruption_id",
            sa.String(length=64),
            sa.ForeignKey("disruptions.disruption_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "trip_id",
            sa.String(length=64),
            sa.ForeignKey("trips.trip_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("previous_booking_id", sa.String(length=64), nullable=True),
        sa.Column("available_options_json", postgresql.JSONB(), nullable=False),
        sa.Column("selected_option_json", postgresql.JSONB(), nullable=True),
        sa.Column("provider_name", sa.String(length=64), nullable=True),
        sa.Column("quoted_price_amount", sa.Numeric(precision=12, scale=2), nullable=True),
        sa.Column("quoted_price_currency", sa.String(length=3), nullable=True),
        sa.Column("approval_expires_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approval_channel", sa.String(length=32), nullable=True),
        sa.Column("approved_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.String(length=128), nullable=True),
        sa.Column("payment_status", sa.String(length=32), nullable=False, server_default="NONE"),
        sa.Column("payment_ref", sa.String(length=128), nullable=True),
        sa.Column("payment_hold_ref", sa.String(length=160), nullable=True),
        sa.Column("payment_capture_ref", sa.String(length=160), nullable=True),
        sa.Column("payment_release_ref", sa.String(length=160), nullable=True),
        sa.Column("payment_refund_ref", sa.String(length=160), nullable=True),
        sa.Column("booking_started_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("provider_booking_ref", sa.String(length=128), nullable=True),
        sa.Column("status_check_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_status_checks", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("payment_settlement_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "max_payment_settlement_attempts", sa.Integer(), nullable=False, server_default="3"
        ),
        sa.Column(
            "manual_review_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("lease_owner", sa.String(length=128), nullable=True),
        sa.Column("lease_expires_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_bookings_idempotency_key"),
        sa.UniqueConstraint(
            "disruption_id",
            "attempt_number",
            name="uq_bookings_disruption_attempt",
        ),
    )
    op.create_index("ix_bookings_disruption_id", "bookings", ["disruption_id"])
    op.create_index("ix_bookings_trip_id", "bookings", ["trip_id"])
    op.create_index("ix_bookings_state", "bookings", ["state"])
    op.create_index(
        "uq_one_active_booking_per_disruption",
        "bookings",
        ["disruption_id"],
        unique=True,
        postgresql_where=sa.text(
            "state IN ('DETECTED', 'SEARCHED', 'APPROVED', 'PAYMENT_HELD', 'BOOKING', 'UNKNOWN')"
        ),
    )

    op.create_table(
        "audit_events",
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=False), primary_key=True),
        sa.Column("event_id", sa.String(length=128), nullable=False, unique=True),
        sa.Column(
            "trip_id",
            sa.String(length=64),
            sa.ForeignKey("trips.trip_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("disruption_id", sa.String(length=64), nullable=False),
        sa.Column("booking_id", sa.String(length=64), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("from_state", sa.String(length=32), nullable=True),
        sa.Column("to_state", sa.String(length=32), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("payload_json", postgresql.JSONB(), nullable=False),
        sa.Column("occurred_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audit_events_trip_id", "audit_events", ["trip_id"])
    op.create_index("ix_audit_events_disruption_id", "audit_events", ["disruption_id"])
    op.create_index("ix_audit_events_booking_id", "audit_events", ["booking_id"])

    op.create_table(
        "outbox_events",
        sa.Column("outbox_id", sa.String(length=64), primary_key=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload_json", postgresql.JSONB(), nullable=False),
        sa.Column("dedupe_key", sa.String(length=160), nullable=True, unique=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked_by", sa.String(length=128), nullable=True),
        sa.Column("locked_until_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_outbox_status_available", "outbox_events", ["status", "available_at_utc"]
    )

    op.create_table(
        "simulated_payments",
        sa.Column("payment_ref", sa.String(length=128), primary_key=True),
        sa.Column("hold_idempotency_key", sa.String(length=160), nullable=False, unique=True),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at_utc", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "simulated_payment_ops",
        sa.Column("operation", sa.String(length=32), primary_key=True),
        sa.Column("idempotency_key", sa.String(length=160), primary_key=True),
        sa.Column("payment_ref", sa.String(length=128), nullable=True),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("simulated_payment_ops")
    op.drop_table("simulated_payments")
    op.drop_index("ix_outbox_status_available", table_name="outbox_events")
    op.drop_table("outbox_events")
    op.drop_index("ix_audit_events_booking_id", table_name="audit_events")
    op.drop_index("ix_audit_events_disruption_id", table_name="audit_events")
    op.drop_index("ix_audit_events_trip_id", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_index("uq_one_active_booking_per_disruption", table_name="bookings")
    op.drop_index("ix_bookings_state", table_name="bookings")
    op.drop_index("ix_bookings_trip_id", table_name="bookings")
    op.drop_index("ix_bookings_disruption_id", table_name="bookings")
    op.drop_table("bookings")
    op.drop_index("ix_disruptions_trip_id", table_name="disruptions")
    op.drop_table("disruptions")
    op.drop_table("processed_events")
    op.drop_index("ix_trips_session_id", table_name="trips")
    op.drop_index("ix_trips_user_id", table_name="trips")
    op.drop_table("trips")
