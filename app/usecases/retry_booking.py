"""Explicit user-requested new booking attempt after FAILED or EXPIRED."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from app.domain.errors import (
    ActiveBookingExistsError,
    PaymentNotSettledError,
    ValidationError,
)
from app.domain.models import ApprovalChannel, AuditEvent, Booking, PaymentStatus
from app.domain.money import FxRates
from app.domain.ranking import RankedOption
from app.domain.states import (
    NON_REBOOKABLE_STATES,
    RETRYABLE_TERMINAL_STATES,
    BookingState,
)
from app.ports.clock import ClockPort
from app.ports.notifier import NotifierPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.usecases.book_option import authorize_user_action
from app.usecases.provider_registry import ProviderRegistry
from app.usecases.search_options import search_options


@dataclass(frozen=True, slots=True)
class RetryBookingResult:
    booking: Booking
    ranked_options: tuple[RankedOption, ...]


_SETTLED_FOR_RETRY: frozenset[PaymentStatus] = frozenset({
    PaymentStatus.NONE,
    PaymentStatus.RELEASED,
})


def start_retry_booking(
    *,
    disruption_id: str,
    channel: ApprovalChannel,
    actor_id: str,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    notifier: NotifierPort,
    clock: ClockPort,
    session_id: str | None = None,
    fx_rates: FxRates | None = None,
    preference_parser: PreferenceParserPort | None = None,
    auto_search: bool = True,
) -> RetryBookingResult:
    """Create a fresh booking attempt after FAILED or EXPIRED, keeping prior history.

    Refuses if any attempt is active, UNKNOWN, or CONFIRMED, or if the previous
    attempt's payment is not NONE or RELEASED.
    """
    disruption = repo.get_disruption(disruption_id)
    if disruption is None:
        raise ValidationError(f"Disruption not found: {disruption_id!r}")
    trip = repo.get_trip(disruption.trip_id)
    rules = repo.get_user_rules(disruption.trip_id)
    if trip is None or rules is None:
        raise ValidationError(f"Trip or rules not found for disruption {disruption_id!r}")

    authorize_user_action(
        trip=trip,
        channel=channel,
        actor_id=actor_id,
        session_id=session_id,
        registry=registry,
    )

    attempts = repo.list_bookings_for_disruption(disruption_id)
    if not attempts:
        raise ValidationError(f"No prior booking attempts found for {disruption_id!r}")

    for existing in attempts:
        if existing.state in NON_REBOOKABLE_STATES:
            raise ActiveBookingExistsError(
                f"Cannot start a new booking attempt while attempt {existing.booking_id!r} "
                f"is in state {existing.state.value}"
            )

    latest = attempts[-1]
    if latest.state not in RETRYABLE_TERMINAL_STATES:
        raise ValidationError(
            f"New booking attempt is allowed only after FAILED or EXPIRED "
            f"(latest attempt is {latest.state.value})"
        )

    if latest.payment_status not in _SETTLED_FOR_RETRY:
        raise PaymentNotSettledError(
            f"Cannot retry booking while previous attempt {latest.booking_id!r} "
            f"payment status is {latest.payment_status.value} (must be NONE or RELEASED)"
        )

    for earlier in attempts[:-1]:
        if earlier.payment_status in {PaymentStatus.HELD, PaymentStatus.CAPTURED}:
            raise PaymentNotSettledError(
                f"Cannot retry booking while prior attempt {earlier.booking_id!r} "
                f"payment status is {earlier.payment_status.value}"
            )

    now = clock.now_utc()
    new_booking_id = f"bkg_{uuid4().hex[:12]}"
    new_booking = Booking(
        booking_id=new_booking_id,
        disruption_id=disruption_id,
        trip_id=trip.trip_id,
        user_id=trip.user_id,
        state=BookingState.DETECTED,
        idempotency_key=f"idem_{disruption_id}_{new_booking_id}",
        created_at_utc=now,
        updated_at_utc=now,
        max_status_checks=registry.config.max_status_checks,
        max_payment_settlement_attempts=registry.config.max_payment_settlement_attempts,
        attempt_number=latest.attempt_number + 1,
        previous_booking_id=latest.booking_id,
    )
    audit = AuditEvent(
        event_id=f"aud_{uuid4().hex}",
        trip_id=trip.trip_id,
        disruption_id=disruption_id,
        booking_id=new_booking_id,
        event_type="RETRY_BOOKING_REQUESTED",
        from_state=None,
        to_state=BookingState.DETECTED,
        actor=actor_id,
        occurred_at_utc=now,
        payload={
            "previous_booking_id": latest.booking_id,
            "previous_state": latest.state.value,
            "attempt_number": new_booking.attempt_number,
            "channel": channel.value,
        },
    )
    outbox = (
        None
        if auto_search
        else [("search_options", {"booking_id": new_booking_id, "trip_id": trip.trip_id})]
    )
    repo.create_booking(new_booking, audit, outbox_events=outbox)

    if not auto_search:
        return RetryBookingResult(booking=new_booking, ranked_options=())

    updated, ranked = search_options(
        booking=new_booking,
        trip=trip,
        rules=rules,
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
        fx_rates=fx_rates,
        preference_parser=preference_parser,
        actor=actor_id,
    )
    return RetryBookingResult(booking=updated, ranked_options=tuple(ranked))
