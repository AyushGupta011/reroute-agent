"""Handle an incoming flight cancellation event with strict deduplication."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from app.domain.errors import (
    ActiveBookingExistsError,
    DuplicateDisruptionError,
    DuplicateEventError,
    ValidationError,
)
from app.domain.models import AuditEvent, Booking, Disruption, DisruptionEvent
from app.domain.money import FxRates
from app.domain.ranking import RankedOption
from app.domain.states import BookingState
from app.ports.clock import ClockPort
from app.ports.notifier import NotifierPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.usecases.provider_registry import ProviderRegistry
from app.usecases.search_options import search_options

HandleStatus = Literal[
    "created",
    "ignored_non_cancellation",
    "duplicate_event",
    "duplicate_disruption",
]


@dataclass(frozen=True, slots=True)
class HandleCancellationResult:
    status: HandleStatus
    disruption: Disruption | None = None
    booking: Booking | None = None
    ranked_options: tuple[RankedOption, ...] = ()


def handle_cancellation(
    event: DisruptionEvent,
    *,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    notifier: NotifierPort,
    clock: ClockPort,
    fx_rates: FxRates | None = None,
    preference_parser: PreferenceParserPort | None = None,
    auto_search: bool = True,
    actor: str = "system:flight_status",
) -> HandleCancellationResult:
    """Record a unique cancellation disruption and optionally search replacements."""
    if event.status != "CANCELLED":
        return HandleCancellationResult(status="ignored_non_cancellation")

    if repo.has_processed_event(event.event_id):
        existing = repo.get_disruption_by_natural_key(
            event.trip_id, event.flight_number, event.flight_date
        )
        active = (
            repo.get_active_booking_for_disruption(existing.disruption_id)
            if existing is not None
            else None
        )
        return HandleCancellationResult(
            status="duplicate_event",
            disruption=existing,
            booking=active,
        )

    existing_disruption = repo.get_disruption_by_natural_key(
        event.trip_id, event.flight_number, event.flight_date
    )
    if existing_disruption is not None:
        active = repo.get_active_booking_for_disruption(existing_disruption.disruption_id)
        return HandleCancellationResult(
            status="duplicate_disruption",
            disruption=existing_disruption,
            booking=active,
        )

    trip = repo.get_trip(event.trip_id)
    rules = repo.get_user_rules(event.trip_id)
    if trip is None or rules is None:
        raise ValidationError(f"Trip or rules not found for trip_id={event.trip_id!r}")

    now = clock.now_utc()
    disruption_id = f"dis_{uuid4().hex[:12]}"
    booking_id = f"bkg_{uuid4().hex[:12]}"
    idempotency_key = f"idem_{disruption_id}_{booking_id}"

    disruption = Disruption(
        disruption_id=disruption_id,
        trip_id=trip.trip_id,
        flight_number=event.flight_number,
        flight_date=event.flight_date,
        event_id=event.event_id,
        reason=event.reason,
        detected_at_utc=now,
    )
    booking = Booking(
        booking_id=booking_id,
        disruption_id=disruption_id,
        trip_id=trip.trip_id,
        user_id=trip.user_id,
        state=BookingState.DETECTED,
        idempotency_key=idempotency_key,
        created_at_utc=now,
        updated_at_utc=now,
        max_status_checks=registry.config.max_status_checks,
        max_payment_settlement_attempts=registry.config.max_payment_settlement_attempts,
    )
    audit = AuditEvent(
        event_id=f"aud_{uuid4().hex}",
        trip_id=trip.trip_id,
        disruption_id=disruption_id,
        booking_id=booking_id,
        event_type="DISRUPTION_DETECTED",
        from_state=None,
        to_state=BookingState.DETECTED,
        actor=actor,
        occurred_at_utc=now,
        payload={
            "source_event_id": event.event_id,
            "flight_number": event.flight_number,
            "flight_date": event.flight_date.isoformat(),
            "reason": event.reason,
        },
    )

    outbox = (
        None
        if auto_search
        else [("search_options", {"booking_id": booking_id, "trip_id": trip.trip_id})]
    )

    try:
        repo.create_disruption_with_booking(
            disruption, booking, audit, outbox_events=outbox
        )
    except DuplicateEventError:
        existing = repo.get_disruption_by_natural_key(
            event.trip_id, event.flight_number, event.flight_date
        )
        active = (
            repo.get_active_booking_for_disruption(existing.disruption_id)
            if existing is not None
            else None
        )
        return HandleCancellationResult(
            status="duplicate_event",
            disruption=existing,
            booking=active,
        )
    except (DuplicateDisruptionError, ActiveBookingExistsError):
        existing = repo.get_disruption_by_natural_key(
            event.trip_id, event.flight_number, event.flight_date
        )
        active = (
            repo.get_active_booking_for_disruption(existing.disruption_id)
            if existing is not None
            else None
        )
        return HandleCancellationResult(
            status="duplicate_disruption",
            disruption=existing,
            booking=active,
        )

    if not auto_search:
        return HandleCancellationResult(
            status="created",
            disruption=disruption,
            booking=booking,
        )

    updated_booking, ranked = search_options(
        booking=booking,
        trip=trip,
        rules=rules,
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
        fx_rates=fx_rates,
        preference_parser=preference_parser,
        actor=actor,
    )
    return HandleCancellationResult(
        status="created",
        disruption=disruption,
        booking=updated_booking,
        ranked_options=tuple(ranked),
    )
