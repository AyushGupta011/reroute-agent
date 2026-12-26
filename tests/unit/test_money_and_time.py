"""Tests for UTC/IST time helpers and Money/FX conversion safety."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.domain.errors import CurrencyMismatchError, ValidationError
from app.domain.money import FxRates, Money
from app.domain.time_utils import IST, UTC, ensure_utc, format_ist, to_ist


def test_utc_and_ist_conversion() -> None:
    dt_utc = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
    assert to_ist(dt_utc).hour == 13
    assert to_ist(dt_utc).minute == 30
    assert to_ist(dt_utc).tzinfo == IST
    assert format_ist(dt_utc) == "2026-12-28 13:30 IST"

    # Normalize non-UTC offset to UTC
    dt_plus2 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone(timedelta(hours=2)))
    assert ensure_utc(dt_plus2) == dt_utc


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ensure_utc(datetime(2026, 12, 28, 8, 0))


def test_money_validation_and_same_currency_ops() -> None:
    a = Money("100.5", "inr")
    b = Money(Decimal("49.50"), "INR")
    assert a.currency == "INR"
    assert a.amount == Decimal("100.50")
    assert a + b == Money("150.00", "INR")
    assert a - b == Money("51.00", "INR")
    assert b < a

    with pytest.raises(ValidationError):
        Money("-1", "INR")
    with pytest.raises(ValidationError):
        Money("10", "IN")
    with pytest.raises(ValidationError):
        Money("NaN", "INR")
    with pytest.raises(ValidationError):
        _ = b - a


def test_money_refuses_implicit_cross_currency_comparison() -> None:
    inr = Money("5000", "INR")
    usd = Money("60", "USD")
    with pytest.raises(CurrencyMismatchError):
        _ = inr < usd
    with pytest.raises(CurrencyMismatchError):
        _ = inr <= usd
    with pytest.raises(CurrencyMismatchError):
        _ = inr + usd


def test_fx_rates_explicit_only() -> None:
    rates = FxRates({("USD", "INR"): Decimal("84.00")})
    assert rates.convert(Money("100", "USD"), "INR") == Money("8400.00", "INR")
    assert rates.convert(Money("500", "INR"), "INR") == Money("500.00", "INR")

    # Reverse pair is NOT silently inverted
    with pytest.raises(CurrencyMismatchError):
        rates.convert(Money("8400", "INR"), "USD")

    with pytest.raises(CurrencyMismatchError):
        FxRates().convert(Money("10", "EUR"), "INR")
