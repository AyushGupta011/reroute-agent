"""UTC storage and IST (Asia/Kolkata, UTC+05:30) display helpers."""

from datetime import UTC, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), name="IST")


def ensure_utc(dt: datetime, *, field_name: str = "timestamp") -> datetime:
    """Validate that a datetime is timezone-aware and normalize it to UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return dt.astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
    """Convert a timezone-aware datetime to IST."""
    return ensure_utc(dt).astimezone(IST)


def format_ist(dt: datetime) -> str:
    """Format a timezone-aware datetime for display in IST."""
    return to_ist(dt).strftime("%Y-%m-%d %H:%M IST")
