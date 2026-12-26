"""Booking workflow state machine and allowed transitions."""

from enum import StrEnum

from app.domain.errors import InvalidStateTransitionError


class BookingState(StrEnum):
    DETECTED = "DETECTED"
    SEARCHED = "SEARCHED"
    NO_OPTIONS = "NO_OPTIONS"
    APPROVED = "APPROVED"
    EXPIRED = "EXPIRED"
    PAYMENT_HELD = "PAYMENT_HELD"
    BOOKING = "BOOKING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


ALLOWED_TRANSITIONS: dict[BookingState, frozenset[BookingState]] = {
    BookingState.DETECTED: frozenset({
        BookingState.SEARCHED,
        BookingState.NO_OPTIONS,
    }),
    BookingState.SEARCHED: frozenset({
        BookingState.APPROVED,
        BookingState.EXPIRED,
    }),
    BookingState.APPROVED: frozenset({
        BookingState.PAYMENT_HELD,
        BookingState.SEARCHED,
        BookingState.NO_OPTIONS,
        BookingState.EXPIRED,
        BookingState.FAILED,
    }),
    BookingState.PAYMENT_HELD: frozenset({
        BookingState.BOOKING,
        BookingState.FAILED,
    }),
    BookingState.BOOKING: frozenset({
        BookingState.CONFIRMED,
        BookingState.FAILED,
        BookingState.UNKNOWN,
    }),
    BookingState.UNKNOWN: frozenset({
        BookingState.CONFIRMED,
        BookingState.FAILED,
    }),
    BookingState.NO_OPTIONS: frozenset(),
    BookingState.EXPIRED: frozenset(),
    BookingState.CONFIRMED: frozenset(),
    BookingState.FAILED: frozenset(),
}

ACTIVE_BOOKING_STATES: frozenset[BookingState] = frozenset({
    BookingState.DETECTED,
    BookingState.SEARCHED,
    BookingState.APPROVED,
    BookingState.PAYMENT_HELD,
    BookingState.BOOKING,
    BookingState.UNKNOWN,
})

TERMINAL_STATES: frozenset[BookingState] = frozenset({
    BookingState.NO_OPTIONS,
    BookingState.EXPIRED,
    BookingState.CONFIRMED,
    BookingState.FAILED,
})

RETRYABLE_TERMINAL_STATES: frozenset[BookingState] = frozenset({
    BookingState.FAILED,
    BookingState.EXPIRED,
})

NON_REBOOKABLE_STATES: frozenset[BookingState] = ACTIVE_BOOKING_STATES | frozenset({
    BookingState.CONFIRMED,
})


def can_transition(current: BookingState, target: BookingState) -> bool:
    return target in ALLOWED_TRANSITIONS[current]


def validate_transition(current: BookingState, target: BookingState) -> None:
    if not can_transition(current, target):
        raise InvalidStateTransitionError(
            f"Transition {current.value} -> {target.value} is not allowed"
        )
