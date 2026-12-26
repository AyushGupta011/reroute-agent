"""Exhaustive tests for the booking state machine transition table."""

import pytest

from app.domain.errors import InvalidStateTransitionError
from app.domain.states import (
    ACTIVE_BOOKING_STATES,
    ALLOWED_TRANSITIONS,
    NON_REBOOKABLE_STATES,
    RETRYABLE_TERMINAL_STATES,
    TERMINAL_STATES,
    BookingState,
    can_transition,
    validate_transition,
)


def test_state_sets_cover_all_states() -> None:
    all_states = set(BookingState)
    combined = ACTIVE_BOOKING_STATES | TERMINAL_STATES
    overlap = ACTIVE_BOOKING_STATES & TERMINAL_STATES
    expected_non_rebookable = ACTIVE_BOOKING_STATES | {BookingState.CONFIRMED}
    expected_retryable = {BookingState.FAILED, BookingState.EXPIRED}
    assert len(all_states) == 10
    assert combined == all_states
    assert not overlap
    assert expected_non_rebookable == NON_REBOOKABLE_STATES
    assert expected_retryable == RETRYABLE_TERMINAL_STATES
    assert set(ALLOWED_TRANSITIONS.keys()) == all_states


def test_exhaustive_transition_matrix() -> None:
    for src in BookingState:
        for dst in BookingState:
            expected = dst in ALLOWED_TRANSITIONS[src]
            assert can_transition(src, dst) is expected, f"{src} -> {dst}"
            if expected:
                validate_transition(src, dst)
            else:
                with pytest.raises(InvalidStateTransitionError):
                    validate_transition(src, dst)
