"""Pure filtering and ranking rules for replacement travel options."""

from __future__ import annotations

from collections.abc import Iterable, Set
from dataclasses import dataclass
from datetime import datetime

from app.domain.models import Option, UserRules
from app.domain.money import FxRates, Money
from app.domain.time_utils import ensure_utc


@dataclass(frozen=True, slots=True)
class RankedOption:
    option: Option
    converted_price: Money
    door_to_door_arrival_utc: datetime


def rank_options(
    options: Iterable[Option],
    rules: UserRules,
    fx_rates: FxRates | None = None,
    *,
    now_utc: datetime | None = None,
    origin: str | None = None,
    destination: str | None = None,
    exclude_option_ids: Set[str] = frozenset(),
    top_n: int = 3,
) -> list[RankedOption]:
    """Filter options against rules & availability, sort, and return the top N.

    Sort order:
      1. door_to_door_arrival_utc (arrival + destination transfer + buffer)
      2. converted price in rules.max_price.currency
      3. number of transfers
      4. option_id (deterministic tie-breaker)

    Raises CurrencyMismatchError if any available, allowed-mode option uses a different
    currency than rules.max_price.currency without an explicit FX conversion rate.
    """
    if top_n <= 0:
        return []
    rates = fx_rates if fx_rates is not None else FxRates()
    ref_time = ensure_utc(now_utc) if now_utc is not None else None
    expected_origin = origin.strip().upper() if origin is not None else None
    expected_dest = destination.strip().upper() if destination is not None else None

    eligible: list[RankedOption] = []
    for option in options:
        if option.option_id in exclude_option_ids:
            continue
        if option.seats_available <= 0:
            continue
        if option.mode not in rules.allowed_modes:
            continue
        if expected_origin is not None and option.origin != expected_origin:
            continue
        if expected_dest is not None and option.destination != expected_dest:
            continue
        if ref_time is not None and option.earliest_leave_utc() < ref_time:
            continue

        # Convert currency explicitly before any price comparison.
        converted_price = rates.convert(option.price, rules.max_price.currency)
        door_to_door = option.door_to_door_arrival_utc(rules.buffer_minutes)

        if door_to_door > rules.latest_arrival_utc:
            continue
        if converted_price > rules.max_price:
            continue

        eligible.append(
            RankedOption(
                option=option,
                converted_price=converted_price,
                door_to_door_arrival_utc=door_to_door,
            )
        )

    eligible.sort(
        key=lambda item: (
            item.door_to_door_arrival_utc,
            item.converted_price.amount,
            item.option.transfers,
            item.option.option_id,
        )
    )
    return eligible[:top_n]
