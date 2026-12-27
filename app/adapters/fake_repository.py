"""In-memory repository enforcing uniqueness, partial-unique active rule, CAS, and leases."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import date, datetime, timedelta

from app.domain.errors import (
    ActiveBookingExistsError,
    BookingConflictError,
    DomainError,
    DuplicateDisruptionError,
    DuplicateEventError,
)
from app.domain.models import AuditEvent, Booking, Disruption, PaymentStatus, Trip, UserRules
from app.domain.states import ACTIVE_BOOKING_STATES, NON_REBOOKABLE_STATES, BookingState
from app.domain.time_utils import ensure_utc


class InMemoryRepository:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._trips: dict[str, Trip] = {}
        self._rules: dict[str, UserRules] = {}
        self._processed_events: set[str] = set()
        self._disruptions: dict[str, Disruption] = {}
        self._disruption_by_natural_key: dict[tuple[str, str, date], str] = {}
        self._bookings: dict[str, Booking] = {}
        self._timeline: dict[str, list[AuditEvent]] = {}
        self.outbox_events: list[tuple[str, dict[str, object]]] = []

    def save_trip(self, trip: Trip, rules: UserRules) -> None:
        with self._lock:
            self._trips[trip.trip_id] = trip
            self._rules[trip.trip_id] = rules
            self._timeline.setdefault(trip.trip_id, [])

    def get_trip(self, trip_id: str) -> Trip | None:
        with self._lock:
            return self._trips.get(trip_id)

    def list_demo_trips_for_session(self, session_id: str) -> list[Trip]:
        with self._lock:
            return [
                t
                for t in self._trips.values()
                if t.is_demo and t.session_id == session_id
            ]

    def get_user_rules(self, trip_id: str) -> UserRules | None:
        with self._lock:
            return self._rules.get(trip_id)

    def update_user_rules(self, trip_id: str, rules: UserRules) -> None:
        with self._lock:
            if trip_id not in self._trips:
                raise DomainError(f"Unknown trip_id: {trip_id!r}")
            self._rules[trip_id] = rules

    def has_processed_event(self, event_id: str) -> bool:
        with self._lock:
            return event_id in self._processed_events

    def get_disruption_by_natural_key(
        self,
        trip_id: str,
        flight_number: str,
        flight_date: date,
    ) -> Disruption | None:
        with self._lock:
            key = (trip_id, flight_number.strip().upper(), flight_date)
            dis_id = self._disruption_by_natural_key.get(key)
            return self._disruptions.get(dis_id) if dis_id is not None else None

    def get_disruption(self, disruption_id: str) -> Disruption | None:
        with self._lock:
            return self._disruptions.get(disruption_id)

    def create_disruption_with_booking(
        self,
        disruption: Disruption,
        booking: Booking,
        audit_event: AuditEvent,
        *,
        outbox_events: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None:
        with self._lock:
            if disruption.event_id in self._processed_events:
                raise DuplicateEventError(f"Event {disruption.event_id!r} already processed")
            if disruption.natural_key in self._disruption_by_natural_key:
                raise DuplicateDisruptionError(
                    f"Disruption already exists for {disruption.natural_key!r}"
                )
            for existing in self._bookings.values():
                if (
                    existing.disruption_id == disruption.disruption_id
                    and existing.state in ACTIVE_BOOKING_STATES
                ):
                    raise ActiveBookingExistsError(
                        f"Active booking already exists for disruption {disruption.disruption_id!r}"
                    )
            self._processed_events.add(disruption.event_id)
            self._disruptions[disruption.disruption_id] = disruption
            self._disruption_by_natural_key[disruption.natural_key] = disruption.disruption_id
            self._bookings[booking.booking_id] = booking
            self._timeline.setdefault(audit_event.trip_id, []).append(audit_event)
            if outbox_events:
                self.outbox_events.extend(outbox_events)

    def create_booking(
        self,
        booking: Booking,
        audit_event: AuditEvent,
        *,
        outbox_events: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None:
        with self._lock:
            if booking.disruption_id not in self._disruptions:
                raise DomainError(f"Unknown disruption_id: {booking.disruption_id!r}")
            for existing in self._bookings.values():
                if (
                    existing.disruption_id == booking.disruption_id
                    and existing.state in NON_REBOOKABLE_STATES
                ):
                    raise ActiveBookingExistsError(
                        "Cannot create a new booking while an attempt is active, "
                        f"UNKNOWN, or CONFIRMED (found {existing.state.value})"
                    )
            self._bookings[booking.booking_id] = booking
            self._timeline.setdefault(audit_event.trip_id, []).append(audit_event)
            if outbox_events:
                self.outbox_events.extend(outbox_events)

    def claim_booking_lease(
        self,
        booking_id: str,
        *,
        owner: str,
        now_utc: datetime,
        lease_ttl_seconds: int,
        expected_states: set[BookingState] | None = None,
    ) -> Booking | None:
        now = ensure_utc(now_utc)
        expires = now + timedelta(seconds=lease_ttl_seconds)
        with self._lock:
            current = self._bookings.get(booking_id)
            if current is None:
                return None
            if expected_states is not None and current.state not in expected_states:
                return None
            if current.has_active_lease(now) and current.lease_owner != owner:
                return None
            claimed = replace(
                current,
                lease_owner=owner,
                lease_expires_at_utc=expires,
                version=current.version + 1,
            )
            self._bookings[booking_id] = claimed
            return claimed

    def renew_booking_lease(
        self,
        booking_id: str,
        *,
        owner: str,
        now_utc: datetime,
        lease_ttl_seconds: int,
    ) -> bool:
        now = ensure_utc(now_utc)
        expires = now + timedelta(seconds=lease_ttl_seconds)
        with self._lock:
            current = self._bookings.get(booking_id)
            if current is None or current.lease_owner != owner:
                return False
            self._bookings[booking_id] = replace(current, lease_expires_at_utc=expires)
            return True

    def release_booking_lease(self, booking_id: str, *, owner: str) -> None:
        with self._lock:
            current = self._bookings.get(booking_id)
            if current is None or current.lease_owner != owner:
                return
            self._bookings[booking_id] = replace(
                current,
                lease_owner=None,
                lease_expires_at_utc=None,
                version=current.version + 1,
            )

    def get_booking(self, booking_id: str) -> Booking | None:
        with self._lock:
            return self._bookings.get(booking_id)

    def get_active_booking_for_disruption(self, disruption_id: str) -> Booking | None:
        with self._lock:
            for booking in self._bookings.values():
                if (
                    booking.disruption_id == disruption_id
                    and booking.state in ACTIVE_BOOKING_STATES
                ):
                    return booking
            return None

    def list_bookings_for_disruption(self, disruption_id: str) -> list[Booking]:
        with self._lock:
            items = [b for b in self._bookings.values() if b.disruption_id == disruption_id]
            items.sort(key=lambda b: (b.attempt_number, b.created_at_utc, b.booking_id))
            return items

    def list_bookings_for_trip(self, trip_id: str) -> list[Booking]:
        with self._lock:
            return [b for b in self._bookings.values() if b.trip_id == trip_id]

    def list_bookings_in_states(self, states: set[BookingState]) -> list[Booking]:
        with self._lock:
            return [b for b in self._bookings.values() if b.state in states]

    def list_pending_settlement_bookings(self) -> list[Booking]:
        with self._lock:
            return [
                b
                for b in self._bookings.values()
                if not b.manual_review_required
                and (
                    (
                        b.state is BookingState.CONFIRMED
                        and b.payment_status is PaymentStatus.HELD
                    )
                    or (
                        b.state is BookingState.FAILED
                        and b.payment_status in {PaymentStatus.HELD, PaymentStatus.CAPTURED}
                    )
                )
            ]

    def list_stale_in_states(
        self,
        states: set[BookingState],
        cutoff_utc: datetime,
    ) -> list[Booking]:
        cutoff = ensure_utc(cutoff_utc)
        with self._lock:
            result: list[Booking] = []
            for b in self._bookings.values():
                if b.state not in states:
                    continue
                stamp = (
                    b.booking_started_at_utc
                    if b.state is BookingState.BOOKING and b.booking_started_at_utc is not None
                    else b.updated_at_utc
                )
                if stamp <= cutoff:
                    result.append(b)
            return result

    def save_booking(
        self,
        booking: Booking,
        *,
        expected_version: int,
        audit_event: AuditEvent | None = None,
        lease_owner: str | None = None,
    ) -> None:
        with self._lock:
            current = self._bookings.get(booking.booking_id)
            if current is None:
                if booking.state in NON_REBOOKABLE_STATES:
                    for other in self._bookings.values():
                        if (
                            other.disruption_id == booking.disruption_id
                            and other.state in NON_REBOOKABLE_STATES
                        ):
                            raise ActiveBookingExistsError(
                                "Cannot create a booking while an attempt is active, "
                                "UNKNOWN, or CONFIRMED"
                            )
                self._bookings[booking.booking_id] = booking
            else:
                if current.version != expected_version:
                    raise BookingConflictError(
                        f"Optimistic lock conflict for {booking.booking_id}: "
                        f"expected version {expected_version}, found {current.version}"
                    )
                if lease_owner is not None and current.lease_owner != lease_owner:
                    raise BookingConflictError(
                        f"Lease owner conflict for {booking.booking_id}: "
                        f"expected {lease_owner!r}, found {current.lease_owner!r}"
                    )
                if booking.state in ACTIVE_BOOKING_STATES:
                    for other in self._bookings.values():
                        if (
                            other.booking_id != booking.booking_id
                            and other.disruption_id == booking.disruption_id
                            and other.state in ACTIVE_BOOKING_STATES
                        ):
                            raise ActiveBookingExistsError(
                                "Only one active booking is allowed per disruption"
                            )
                self._bookings[booking.booking_id] = booking
            if audit_event is not None:
                self._timeline.setdefault(audit_event.trip_id, []).append(audit_event)

    def append_audit_event(self, audit_event: AuditEvent) -> None:
        with self._lock:
            self._timeline.setdefault(audit_event.trip_id, []).append(audit_event)

    def list_timeline(self, trip_id: str) -> list[AuditEvent]:
        with self._lock:
            return list(self._timeline.get(trip_id, []))

    def list_stale_bookings(self, cutoff_utc: datetime) -> list[Booking]:
        cutoff = ensure_utc(cutoff_utc)
        with self._lock:
            return [
                b
                for b in self._bookings.values()
                if b.state is BookingState.BOOKING
                and b.booking_started_at_utc is not None
                and b.booking_started_at_utc <= cutoff
            ]
