"""Search, filter, rank, and persist replacement travel options."""

from __future__ import annotations

from collections.abc import Mapping, Set
from datetime import timedelta
from uuid import uuid4

from app.domain.models import AuditEvent, Booking, Option, TravelMode, Trip, UserRules
from app.domain.money import FxRates, Money
from app.domain.ranking import RankedOption, rank_options
from app.domain.states import BookingState
from app.ports.clock import ClockPort
from app.ports.notifier import NotifierPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.usecases.parse_preferences import explain_ranked_options
from app.usecases.provider_registry import ProviderRegistry


def search_options(
    *,
    booking: Booking,
    trip: Trip,
    rules: UserRules,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    notifier: NotifierPort,
    clock: ClockPort,
    fx_rates: FxRates | None = None,
    preference_parser: PreferenceParserPort | None = None,
    exclude_option_ids: Set[str] = frozenset(),
    price_overrides: Mapping[str, Option] | None = None,
    reprompt_kind: str | None = None,
    old_price: Money | None = None,
    new_price: Money | None = None,
    gone_option: Option | None = None,
    actor: str = "system:search_options",
    lease_owner: str | None = None,
) -> tuple[Booking, list[RankedOption]]:
    """Query configured providers for allowed modes, rank top 3, persist & notify."""
    now = clock.now_utc()
    candidates: list[Option] = []

    if TravelMode.FLIGHT in rules.allowed_modes:
        candidates.extend(registry.get_flight_provider().search_flights(trip))
    if TravelMode.BUS in rules.allowed_modes:
        candidates.extend(registry.get_bus_provider().search_buses(trip))

    if price_overrides:
        merged: list[Option] = []
        seen: set[str] = set()
        for opt in candidates:
            if opt.option_id in price_overrides:
                merged.append(price_overrides[opt.option_id])
            else:
                merged.append(opt)
            seen.add(opt.option_id)
        for opt_id, override_opt in price_overrides.items():
            if opt_id not in seen:
                merged.append(override_opt)
        candidates = merged

    ranked = rank_options(
        candidates,
        rules,
        fx_rates,
        now_utc=now,
        origin=trip.origin,
        destination=trip.destination,
        exclude_option_ids=exclude_option_ids,
        top_n=3,
    )

    from_state = booking.state
    expected_version = booking.version

    if not ranked:
        reason = (
            "No replacement options matched your rules and availability."
            if reprompt_kind is None
            else f"No replacement options remain after {reprompt_kind}."
        )
        updated = booking.transition(
            BookingState.NO_OPTIONS,
            now_utc=now,
            available_options=(),
            selected_option=None,
            provider_name=None,
            quoted_price=None,
            approval_expires_at_utc=None,
            approval_channel=None,
            approved_at_utc=None,
            approved_by=None,
            explanation=reason,
        )
        event = AuditEvent(
            event_id=f"aud_{uuid4().hex}",
            trip_id=trip.trip_id,
            disruption_id=booking.disruption_id,
            booking_id=booking.booking_id,
            event_type="NO_OPTIONS_FOUND",
            from_state=from_state,
            to_state=BookingState.NO_OPTIONS,
            actor=actor,
            occurred_at_utc=now,
            payload={"reason": reason, "excluded_option_ids": sorted(exclude_option_ids)},
        )
        repo.save_booking(
            updated,
            expected_version=expected_version,
            audit_event=event,
            lease_owner=lease_owner,
        )
        notifier.send_no_options(trip, updated, reason)
        return updated, []

    explanation = explain_ranked_options(ranked, rules, preference_parser)
    approval_expires = now + timedelta(seconds=registry.config.approval_ttl_seconds)

    updated = booking.transition(
        BookingState.SEARCHED,
        now_utc=now,
        available_options=tuple(item.option for item in ranked),
        selected_option=None,
        provider_name=None,
        quoted_price=None,
        approval_expires_at_utc=approval_expires,
        approval_channel=None,
        approved_at_utc=None,
        approved_by=None,
        explanation=explanation,
    )
    event_type = "OPTIONS_SEARCHED"
    payload: dict[str, object] = {
        "option_ids": [item.option.option_id for item in ranked],
        "approval_expires_at_utc": approval_expires.isoformat(),
    }
    if reprompt_kind == "price_change" and old_price is not None and new_price is not None:
        event_type = "REPROMPT_PRICE_CHANGED"
        payload["old_price"] = str(old_price)
        payload["new_price"] = str(new_price)
    elif reprompt_kind == "option_unavailable" and gone_option is not None:
        event_type = "REPROMPT_OPTION_UNAVAILABLE"
        payload["gone_option_id"] = gone_option.option_id

    event = AuditEvent(
        event_id=f"aud_{uuid4().hex}",
        trip_id=trip.trip_id,
        disruption_id=booking.disruption_id,
        booking_id=booking.booking_id,
        event_type=event_type,
        from_state=from_state,
        to_state=BookingState.SEARCHED,
        actor=actor,
        occurred_at_utc=now,
        payload=payload,
    )
    repo.save_booking(
        updated,
        expected_version=expected_version,
        audit_event=event,
        lease_owner=lease_owner,
    )

    if reprompt_kind == "price_change" and old_price is not None and new_price is not None:
        notifier.send_price_change(trip, updated, old_price, new_price, ranked)
    elif reprompt_kind == "option_unavailable" and gone_option is not None:
        notifier.send_option_unavailable(trip, updated, gone_option, ranked)
    else:
        notifier.send_options(trip, updated, ranked, explanation)

    return updated, ranked
