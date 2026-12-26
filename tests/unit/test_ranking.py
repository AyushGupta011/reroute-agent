"""Tests for option filtering, currency conversion, and ranking order."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.domain.errors import CurrencyMismatchError
from app.domain.models import Option, TravelMode, UserRules
from app.domain.money import FxRates, Money
from app.domain.ranking import rank_options
from app.domain.time_utils import UTC, format_ist

BASE = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)


def _opt(
    option_id: str,
    *,
    mode: TravelMode = TravelMode.FLIGHT,
    dep_offset_min: int = 120,
    arr_offset_min: int = 240,
    price: str = "5000",
    currency: str = "INR",
    seats: int = 2,
    transfers: int = 0,
    to_origin_min: int = 0,
    from_dest_min: int = 0,
    origin: str = "DEL",
    destination: str = "BOM",
) -> Option:
    return Option(
        option_id=option_id,
        provider="fake",
        mode=mode,
        carrier="TestLine",
        service_code=option_id.upper(),
        origin=origin,
        destination=destination,
        departure_utc=BASE + timedelta(minutes=dep_offset_min),
        arrival_utc=BASE + timedelta(minutes=arr_offset_min),
        price=Money(price, currency),
        seats_available=seats,
        transfers=transfers,
        transfer_to_origin_minutes=to_origin_min,
        transfer_from_dest_minutes=from_dest_min,
    )


def test_filters_rules_and_sorts_top_3() -> None:
    rules = UserRules(
        max_price=Money("6000", "INR"),
        latest_arrival_utc=BASE + timedelta(minutes=300),
        allowed_modes=frozenset({TravelMode.FLIGHT, TravelMode.BUS}),
        buffer_minutes=30,
    )
    options = [
        _opt("sold_out", seats=0, arr_offset_min=180),
        _opt("too_expensive", price="6001", arr_offset_min=180),
        _opt("late_after_transfer_buffer", arr_offset_min=260, from_dest_min=20),  # +30 buf = 310
        _opt("unreachable_dep", dep_offset_min=30, to_origin_min=45, arr_offset_min=180),
        _opt("wrong_dest", destination="BLR", arr_offset_min=180),
        _opt("tie_arr_2_transfers", arr_offset_min=240, price="4500", transfers=2),
        _opt("tie_arr_cheap_direct", arr_offset_min=240, price="4500", transfers=0),
        _opt("tie_arr_pricier", arr_offset_min=240, price="5000", transfers=0),
        _opt("earliest", arr_offset_min=210, from_dest_min=10, price="5900"),  # d2d = 250
        _opt("fourth_slower", arr_offset_min=250, from_dest_min=10, price="3000"),  # d2d = 290
    ]

    ranked = rank_options(options, rules, now_utc=BASE, origin="DEL", destination="BOM")
    assert [r.option.option_id for r in ranked] == [
        "earliest",
        "tie_arr_cheap_direct",
        "tie_arr_2_transfers",
    ]
    assert ranked[0].door_to_door_arrival_utc == BASE + timedelta(minutes=250)


def test_allowed_modes_filter() -> None:
    rules = UserRules(
        max_price=Money("6000", "INR"),
        latest_arrival_utc=BASE + timedelta(hours=8),
        allowed_modes=frozenset({TravelMode.FLIGHT}),
        buffer_minutes=15,
    )
    ranked = rank_options(
        [
            _opt("bus1", mode=TravelMode.BUS, arr_offset_min=180),
            _opt("flt1", mode=TravelMode.FLIGHT, arr_offset_min=220),
        ],
        rules,
    )
    assert [r.option.option_id for r in ranked] == ["flt1"]


def test_mixed_currencies_require_explicit_fx() -> None:
    rules = UserRules(
        max_price=Money("6000", "INR"),
        latest_arrival_utc=BASE + timedelta(hours=8),
        allowed_modes=frozenset({TravelMode.FLIGHT}),
        buffer_minutes=15,
    )
    opts = [
        _opt("inr_opt", price="5500", currency="INR", arr_offset_min=200),
        _opt("usd_opt", price="50", currency="USD", arr_offset_min=180),
    ]

    with pytest.raises(CurrencyMismatchError):
        rank_options(opts, rules)

    rates = FxRates({("USD", "INR"): Decimal("84.00")})
    ranked = rank_options(opts, rules, fx_rates=rates)
    assert [r.option.option_id for r in ranked] == ["usd_opt", "inr_opt"]
    assert ranked[0].converted_price == Money("4200.00", "INR")


def test_ties_on_arrival_and_price_broken_by_transfers() -> None:
    rules = UserRules(
        max_price=Money("6000", "INR"),
        latest_arrival_utc=BASE + timedelta(hours=8),
        allowed_modes=frozenset({TravelMode.FLIGHT}),
        buffer_minutes=15,
    )
    opts = [
        _opt("two_stops", arr_offset_min=200, price="4500", transfers=2),
        _opt("direct", arr_offset_min=200, price="4500", transfers=0),
        _opt("one_stop", arr_offset_min=200, price="4500", transfers=1),
    ]
    ranked = rank_options(opts, rules)
    assert [r.option.option_id for r in ranked] == ["direct", "one_stop", "two_stops"]


def test_destination_transfer_flips_order_and_buffer_affects_eligibility() -> None:
    # Earlier flight arrival (200 min) + long airport transfer (50 min) loses to
    # later arrival (220 min) + short transfer (10 min).
    opts = [
        _opt("early_long_transfer", arr_offset_min=200, from_dest_min=50, price="4000"),
        _opt("later_short_transfer", arr_offset_min=220, from_dest_min=10, price="5000"),
    ]
    rules_loose = UserRules(
        max_price=Money("6000", "INR"),
        latest_arrival_utc=BASE + timedelta(minutes=270),
        allowed_modes=frozenset({TravelMode.FLIGHT}),
        buffer_minutes=15,
    )
    ranked_loose = rank_options(opts, rules_loose)
    # d2d: later_short_transfer = 245m, early_long_transfer = 265m
    assert [r.option.option_id for r in ranked_loose] == [
        "later_short_transfer",
        "early_long_transfer",
    ]

    # Increasing buffer_minutes to 30 keeps later_short_transfer (260m <= 270m)
    # and filters out early_long_transfer (280m > 270m).
    rules_tight = UserRules(
        max_price=Money("6000", "INR"),
        latest_arrival_utc=BASE + timedelta(minutes=270),
        allowed_modes=frozenset({TravelMode.FLIGHT}),
        buffer_minutes=30,
    )
    ranked_tight = rank_options(opts, rules_tight)
    assert [r.option.option_id for r in ranked_tight] == ["later_short_transfer"]


def test_arrival_after_midnight_ist() -> None:
    # 18:10 UTC = 23:40 IST (same day); 18:30 UTC = 00:00 IST next day; 19:00 UTC = 00:30 IST
    evening_utc = datetime(2026, 12, 28, 16, 0, tzinfo=UTC)
    rules = UserRules(
        max_price=Money("7000", "INR"),
        latest_arrival_utc=datetime(2026, 12, 28, 19, 30, tzinfo=UTC),
        allowed_modes=frozenset({TravelMode.FLIGHT, TravelMode.BUS}),
        buffer_minutes=15,
    )
    opts = [
        Option(
            option_id="after_midnight_late",
            provider="fake",
            mode=TravelMode.BUS,
            carrier="NightBus",
            service_code="NB2",
            origin="DEL",
            destination="BOM",
            departure_utc=evening_utc,
            arrival_utc=datetime(2026, 12, 28, 19, 0, tzinfo=UTC),
            price=Money("2000", "INR"),
            seats_available=2,
        ),
        Option(
            option_id="after_midnight_exact",
            provider="fake",
            mode=TravelMode.FLIGHT,
            carrier="NightAir",
            service_code="NA1",
            origin="DEL",
            destination="BOM",
            departure_utc=evening_utc,
            arrival_utc=datetime(2026, 12, 28, 18, 30, tzinfo=UTC),
            price=Money("5000", "INR"),
            seats_available=2,
        ),
        Option(
            option_id="before_midnight",
            provider="fake",
            mode=TravelMode.FLIGHT,
            carrier="EveAir",
            service_code="EA1",
            origin="DEL",
            destination="BOM",
            departure_utc=evening_utc,
            arrival_utc=datetime(2026, 12, 28, 18, 10, tzinfo=UTC),
            price=Money("5500", "INR"),
            seats_available=2,
        ),
    ]
    ranked = rank_options(opts, rules)
    assert [r.option.option_id for r in ranked] == [
        "before_midnight",
        "after_midnight_exact",
        "after_midnight_late",
    ]
    assert format_ist(ranked[0].option.arrival_utc) == "2026-12-28 23:40 IST"
    assert format_ist(ranked[1].option.arrival_utc) == "2026-12-29 00:00 IST"
    assert format_ist(ranked[2].door_to_door_arrival_utc) == "2026-12-29 00:45 IST"


def test_exact_max_price_and_exact_latest_arrival_included() -> None:
    rules = UserRules(
        max_price=Money("5000.00", "INR"),
        latest_arrival_utc=BASE + timedelta(minutes=255),
        allowed_modes=frozenset({TravelMode.FLIGHT}),
        buffer_minutes=20,
    )
    # arr 220 + transfer 15 + buffer 20 = 255 exact; price 5000.00 exact
    exact = _opt("exact_boundary", arr_offset_min=220, from_dest_min=15, price="5000.00")
    over_price = _opt("over_price", arr_offset_min=220, from_dest_min=15, price="5000.01")
    over_time = _opt("over_time", arr_offset_min=221, from_dest_min=15, price="4000.00")
    ranked = rank_options([exact, over_price, over_time], rules)
    assert [r.option.option_id for r in ranked] == ["exact_boundary"]


def test_more_than_three_options_returns_top_three_only() -> None:
    rules = UserRules(
        max_price=Money("8000", "INR"),
        latest_arrival_utc=BASE + timedelta(hours=12),
        allowed_modes=frozenset({TravelMode.FLIGHT, TravelMode.BUS}),
        buffer_minutes=10,
    )
    opts = [
        _opt("opt6", arr_offset_min=360, price="3000"),
        _opt("opt2", arr_offset_min=220, price="5000"),
        _opt("opt5", arr_offset_min=300, price="3500"),
        _opt("opt1", arr_offset_min=200, price="5500"),
        _opt("opt4", arr_offset_min=260, price="4000"),
        _opt("opt3", arr_offset_min=240, price="4500"),
    ]
    ranked = rank_options(opts, rules)
    assert len(ranked) == 3
    assert [r.option.option_id for r in ranked] == ["opt1", "opt2", "opt3"]
