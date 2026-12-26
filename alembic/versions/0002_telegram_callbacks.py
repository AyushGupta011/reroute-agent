"""Add telegram_callbacks table for opaque single-use Telegram approval tokens.

Revision ID: 0002_telegram_callbacks
Revises: 0001_initial_schema
Create Date: 2026-12-27
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_telegram_callbacks"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "telegram_callbacks",
        sa.Column("token", sa.String(length=64), primary_key=True),
        sa.Column(
            "booking_id",
            sa.String(length=64),
            sa.ForeignKey("bookings.booking_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("booking_version", sa.Integer(), nullable=False),
        sa.Column("option_id", sa.String(length=128), nullable=False),
        sa.Column("expected_telegram_user_id", sa.String(length=64), nullable=False),
        sa.Column("expires_at_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_telegram_callbacks_booking_id", "telegram_callbacks", ["booking_id"])


def downgrade() -> None:
    op.drop_index("ix_telegram_callbacks_booking_id", table_name="telegram_callbacks")
    op.drop_table("telegram_callbacks")
