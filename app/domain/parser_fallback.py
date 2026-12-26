"""Deterministic fallback preference parser and option explainer (no LLM needed)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal

from app.domain.models import PreferencePatch, TravelMode, UserRules
from app.domain.money import Money
from app.domain.ranking import RankedOption
from app.domain.time_utils import IST, UTC, format_ist

_PRICE_RE = re.compile(
    r"(?:max|under|below|budget|upto|up\s+to)\s*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)",
    re.IGNORECASE,
)
_RUPEE_RE = re.compile(r"(?:₹|inr|rs\.?)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)
_BUFFER_RE = re.compile(r"buffer\s*(?:of)?\s*(\d{1,3})\s*(?:m|min|mins|minutes)", re.IGNORECASE)
_TIME_RE = re.compile(
    r"(?:by|before|arrive\s+by)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*ist)?",
    re.IGNORECASE,
)


def parse_preferences_deterministic(
    text: str,
    base_rules: UserRules,
    trip_date: date,
) -> PreferencePatch:
    """Parse common rule updates from plain English without any external LLM."""
    lowered = text.lower()

    max_price: Money | None = None
    price_match = _PRICE_RE.search(text) or _RUPEE_RE.search(text)
    if price_match:
        raw_amount = price_match.group(1).replace(",", "")
        max_price = Money(Decimal(raw_amount), base_rules.max_price.currency)

    allowed_modes: frozenset[TravelMode] | None = None
    if re.search(r"\bno\s+bus(?:es)?\b|\bflights?\s+only\b", lowered):
        allowed_modes = frozenset({TravelMode.FLIGHT})
    elif re.search(r"\bno\s+flights?\b|\bbus(?:es)?\s+only\b", lowered):
        allowed_modes = frozenset({TravelMode.BUS})
    elif "flight" in lowered and "bus" in lowered:
        allowed_modes = frozenset({TravelMode.FLIGHT, TravelMode.BUS})

    buffer_minutes: int | None = None
    buf_match = _BUFFER_RE.search(text)
    if buf_match:
        buffer_minutes = int(buf_match.group(1))

    latest_arrival_utc: datetime | None = None
    time_match = _TIME_RE.search(text)
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2) or "0")
        meridiem = (time_match.group(3) or "").lower()
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            ist_dt = datetime(
                trip_date.year, trip_date.month, trip_date.day, hour, minute, tzinfo=IST
            )
            latest_arrival_utc = ist_dt.astimezone(UTC)

    return PreferencePatch(
        raw_text=text,
        source="fallback",
        max_price=max_price,
        latest_arrival_utc=latest_arrival_utc,
        allowed_modes=allowed_modes,
        buffer_minutes=buffer_minutes,
    )


def explain_options_deterministic(ranked: Sequence[RankedOption], rules: UserRules) -> str:
    """Build a concise, deterministic IST summary for ranked replacement options."""
    if not ranked:
        return (
            f"No options fit your rules (max {rules.max_price}, "
            f"latest arrival {format_ist(rules.latest_arrival_utc)})."
        )
    lines = ["Top replacement options (sorted by door-to-door arrival, price, transfers):"]
    for idx, item in enumerate(ranked, start=1):
        opt = item.option
        transfer_label = "direct" if opt.transfers == 0 else f"{opt.transfers} transfer(s)"
        lines.append(
            f"{idx}. [{opt.mode.value}] {opt.carrier} {opt.service_code} — "
            f"dep {format_ist(opt.departure_utc)}, "
            f"door-to-door {format_ist(item.door_to_door_arrival_utc)}, "
            f"{item.converted_price}, {transfer_label}"
        )
    return "\n".join(lines)
