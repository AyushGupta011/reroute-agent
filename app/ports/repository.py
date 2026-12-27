"""Persistence port enforcing idempotency, uniqueness, and append-only audit trail."""

from datetime import date, datetime
from typing import Protocol

from app.domain.models import AuditEvent, Booking, Disruption, Trip, UserRules
from app.domain.states import BookingState


class RepositoryPort(Protocol):
    def save_trip(self, trip: Trip, rules: UserRules) -> None: ...

    def get_trip(self, trip_id: str) -> Trip | None: ...

    def list_demo_trips_for_session(self, session_id: str) -> list[Trip]: ...

    def get_user_rules(self, trip_id: str) -> UserRules | None: ...

    def update_user_rules(self, trip_id: str, rules: UserRules) -> None: ...

    def has_processed_event(self, event_id: str) -> bool: ...

    def get_disruption_by_natural_key(
        self,
        trip_id: str,
        flight_number: str,
        flight_date: date,
    ) -> Disruption | None: ...

    def get_disruption(self, disruption_id: str) -> Disruption | None: ...

    def create_disruption_with_booking(
        self,
        disruption: Disruption,
        booking: Booking,
        audit_event: AuditEvent,
        *,
        outbox_events: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None: ...

    def create_booking(
        self,
        booking: Booking,
        audit_event: AuditEvent,
        *,
        outbox_events: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None: ...

    def claim_booking_lease(
        self,
        booking_id: str,
        *,
        owner: str,
        now_utc: datetime,
        lease_ttl_seconds: int,
        expected_states: set[BookingState] | None = None,
    ) -> Booking | None: ...

    def renew_booking_lease(
        self,
        booking_id: str,
        *,
        owner: str,
        now_utc: datetime,
        lease_ttl_seconds: int,
    ) -> bool: ...

    def release_booking_lease(self, booking_id: str, *, owner: str) -> None: ...

    def get_booking(self, booking_id: str) -> Booking | None: ...

    def get_active_booking_for_disruption(self, disruption_id: str) -> Booking | None: ...

    def list_bookings_for_disruption(self, disruption_id: str) -> list[Booking]: ...

    def list_bookings_for_trip(self, trip_id: str) -> list[Booking]: ...

    def list_bookings_in_states(self, states: set[BookingState]) -> list[Booking]: ...

    def list_pending_settlement_bookings(self) -> list[Booking]: ...

    def list_stale_in_states(
        self,
        states: set[BookingState],
        cutoff_utc: datetime,
    ) -> list[Booking]: ...

    def save_booking(
        self,
        booking: Booking,
        *,
        expected_version: int,
        audit_event: AuditEvent | None = None,
        lease_owner: str | None = None,
    ) -> None: ...

    def append_audit_event(self, audit_event: AuditEvent) -> None: ...

    def list_timeline(self, trip_id: str) -> list[AuditEvent]: ...

    def list_stale_bookings(self, cutoff_utc: datetime) -> list[Booking]: ...
