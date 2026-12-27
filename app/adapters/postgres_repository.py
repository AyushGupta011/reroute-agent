"""PostgreSQL repository adapter with CAS, leases, partial unique index, and outbox."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine, and_, case, create_engine, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.db_models import (
    AuditEventRow,
    BookingRow,
    DisruptionRow,
    OutboxEventRow,
    ProcessedEventRow,
    TripRow,
)
from app.domain.errors import (
    ActiveBookingExistsError,
    BookingConflictError,
    DomainError,
    DuplicateDisruptionError,
    DuplicateEventError,
)
from app.domain.models import (
    ApprovalChannel,
    AuditEvent,
    Booking,
    Disruption,
    Option,
    PaymentStatus,
    TravelMode,
    Trip,
    UserRules,
)
from app.domain.money import Money
from app.domain.states import NON_REBOOKABLE_STATES, BookingState
from app.domain.time_utils import ensure_utc


def build_engine(database_url: str) -> Engine:
    return create_engine(database_url, pool_pre_ping=True, future=True)


def _serialize_option(opt: Option) -> dict[str, Any]:
    return {
        "option_id": opt.option_id,
        "provider": opt.provider,
        "mode": opt.mode.value,
        "carrier": opt.carrier,
        "service_code": opt.service_code,
        "origin": opt.origin,
        "destination": opt.destination,
        "departure_utc": opt.departure_utc.isoformat(),
        "arrival_utc": opt.arrival_utc.isoformat(),
        "price_amount": str(opt.price.amount),
        "price_currency": opt.price.currency,
        "seats_available": opt.seats_available,
        "transfers": opt.transfers,
        "transfer_to_origin_minutes": opt.transfer_to_origin_minutes,
        "transfer_from_dest_minutes": opt.transfer_from_dest_minutes,
    }


def _deserialize_option(data: dict[str, Any]) -> Option:
    return Option(
        option_id=data["option_id"],
        provider=data["provider"],
        mode=TravelMode(data["mode"]),
        carrier=data["carrier"],
        service_code=data["service_code"],
        origin=data["origin"],
        destination=data["destination"],
        departure_utc=datetime.fromisoformat(data["departure_utc"]),
        arrival_utc=datetime.fromisoformat(data["arrival_utc"]),
        price=Money(data["price_amount"], data["price_currency"]),
        seats_available=int(data["seats_available"]),
        transfers=int(data.get("transfers", 0)),
        transfer_to_origin_minutes=int(data.get("transfer_to_origin_minutes", 0)),
        transfer_from_dest_minutes=int(data.get("transfer_from_dest_minutes", 0)),
    )


def _row_to_trip(row: TripRow) -> Trip:
    return Trip(
        trip_id=row.trip_id,
        flight_number=row.flight_number,
        flight_date=row.flight_date,
        origin=row.origin,
        destination=row.destination,
        scheduled_arrival_utc=row.scheduled_arrival_utc,
        user_id=row.user_id,
        passenger_name=row.passenger_name,
        linked_telegram_user_id=row.linked_telegram_user_id,
        is_demo=row.is_demo,
        session_id=row.session_id,
    )


def _row_to_rules(row: TripRow) -> UserRules:
    return UserRules(
        max_price=Money(row.max_price_amount, row.max_price_currency),
        latest_arrival_utc=row.latest_arrival_utc,
        allowed_modes=frozenset(TravelMode(m) for m in row.allowed_modes_json),
        buffer_minutes=row.buffer_minutes,
    )


def _row_to_disruption(row: DisruptionRow) -> Disruption:
    return Disruption(
        disruption_id=row.disruption_id,
        trip_id=row.trip_id,
        flight_number=row.flight_number,
        flight_date=row.flight_date,
        event_id=row.event_id,
        reason=row.reason,
        detected_at_utc=row.detected_at_utc,
    )


def _row_to_booking(row: BookingRow) -> Booking:
    quoted = (
        Money(row.quoted_price_amount, row.quoted_price_currency)
        if row.quoted_price_amount is not None and row.quoted_price_currency is not None
        else None
    )
    return Booking(
        booking_id=row.booking_id,
        disruption_id=row.disruption_id,
        trip_id=row.trip_id,
        user_id=row.user_id,
        state=BookingState(row.state),
        idempotency_key=row.idempotency_key,
        created_at_utc=row.created_at_utc,
        updated_at_utc=row.updated_at_utc,
        available_options=tuple(_deserialize_option(o) for o in (row.available_options_json or [])),
        selected_option=(
            _deserialize_option(row.selected_option_json)
            if row.selected_option_json is not None
            else None
        ),
        provider_name=row.provider_name,
        quoted_price=quoted,
        approval_expires_at_utc=row.approval_expires_at_utc,
        approval_channel=(
            ApprovalChannel(row.approval_channel) if row.approval_channel is not None else None
        ),
        approved_at_utc=row.approved_at_utc,
        approved_by=row.approved_by,
        payment_status=PaymentStatus(row.payment_status),
        payment_ref=row.payment_ref,
        payment_hold_ref=row.payment_hold_ref,
        payment_capture_ref=row.payment_capture_ref,
        payment_release_ref=row.payment_release_ref,
        payment_refund_ref=row.payment_refund_ref,
        booking_started_at_utc=row.booking_started_at_utc,
        provider_booking_ref=row.provider_booking_ref,
        status_check_attempts=row.status_check_attempts,
        max_status_checks=row.max_status_checks,
        payment_settlement_attempts=row.payment_settlement_attempts,
        max_payment_settlement_attempts=row.max_payment_settlement_attempts,
        manual_review_required=row.manual_review_required,
        last_error=row.last_error,
        explanation=row.explanation,
        attempt_number=row.attempt_number,
        previous_booking_id=row.previous_booking_id,
        lease_owner=row.lease_owner,
        lease_expires_at_utc=row.lease_expires_at_utc,
        version=row.version,
    )


def _row_to_audit(row: AuditEventRow) -> AuditEvent:
    return AuditEvent(
        event_id=row.event_id,
        trip_id=row.trip_id,
        disruption_id=row.disruption_id,
        booking_id=row.booking_id,
        event_type=row.event_type,
        from_state=BookingState(row.from_state) if row.from_state is not None else None,
        to_state=BookingState(row.to_state) if row.to_state is not None else None,
        actor=row.actor,
        occurred_at_utc=row.occurred_at_utc,
        payload=dict(row.payload_json or {}),
    )


def _booking_values(booking: Booking) -> dict[str, Any]:
    return {
        "state": booking.state.value,
        "available_options_json": [_serialize_option(o) for o in booking.available_options],
        "selected_option_json": (
            _serialize_option(booking.selected_option)
            if booking.selected_option is not None
            else None
        ),
        "provider_name": booking.provider_name,
        "quoted_price_amount": (
            booking.quoted_price.amount if booking.quoted_price is not None else None
        ),
        "quoted_price_currency": (
            booking.quoted_price.currency if booking.quoted_price is not None else None
        ),
        "approval_expires_at_utc": booking.approval_expires_at_utc,
        "approval_channel": (
            booking.approval_channel.value if booking.approval_channel is not None else None
        ),
        "approved_at_utc": booking.approved_at_utc,
        "approved_by": booking.approved_by,
        "payment_status": booking.payment_status.value,
        "payment_ref": booking.payment_ref,
        "payment_hold_ref": booking.payment_hold_ref,
        "payment_capture_ref": booking.payment_capture_ref,
        "payment_release_ref": booking.payment_release_ref,
        "payment_refund_ref": booking.payment_refund_ref,
        "booking_started_at_utc": booking.booking_started_at_utc,
        "provider_booking_ref": booking.provider_booking_ref,
        "status_check_attempts": booking.status_check_attempts,
        "max_status_checks": booking.max_status_checks,
        "payment_settlement_attempts": booking.payment_settlement_attempts,
        "max_payment_settlement_attempts": booking.max_payment_settlement_attempts,
        "manual_review_required": booking.manual_review_required,
        "last_error": booking.last_error,
        "explanation": booking.explanation,
        "lease_owner": booking.lease_owner,
        "lease_expires_at_utc": booking.lease_expires_at_utc,
        "version": booking.version,
        "updated_at_utc": booking.updated_at_utc,
    }


def _audit_row(event: AuditEvent) -> AuditEventRow:
    return AuditEventRow(
        event_id=event.event_id,
        trip_id=event.trip_id,
        disruption_id=event.disruption_id,
        booking_id=event.booking_id,
        event_type=event.event_type,
        from_state=event.from_state.value if event.from_state is not None else None,
        to_state=event.to_state.value if event.to_state is not None else None,
        actor=event.actor,
        payload_json=dict(event.payload),
        occurred_at_utc=event.occurred_at_utc,
    )


def _outbox_row(
    event_type: str,
    payload: dict[str, object],
    *,
    now: datetime,
    dedupe_key: str | None = None,
) -> OutboxEventRow:
    return OutboxEventRow(
        outbox_id=f"obx_{uuid4().hex}",
        event_type=event_type,
        payload_json=dict(payload),
        dedupe_key=dedupe_key,
        status="PENDING",
        attempts=0,
        available_at_utc=now,
        created_at_utc=now,
    )


class PostgresRepository:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._session_factory = sessionmaker(engine, expire_on_commit=False)

    def _session(self) -> Session:
        return self._session_factory()

    def save_trip(self, trip: Trip, rules: UserRules) -> None:
        now = datetime.now(UTC)
        with self._session() as session, session.begin():
            existing = session.get(TripRow, trip.trip_id)
            if existing is None:
                session.add(
                    TripRow(
                        trip_id=trip.trip_id,
                        flight_number=trip.flight_number,
                        flight_date=trip.flight_date,
                        origin=trip.origin,
                        destination=trip.destination,
                        scheduled_arrival_utc=trip.scheduled_arrival_utc,
                        user_id=trip.user_id,
                        passenger_name=trip.passenger_name,
                        linked_telegram_user_id=trip.linked_telegram_user_id,
                        is_demo=trip.is_demo,
                        session_id=trip.session_id,
                        max_price_amount=rules.max_price.amount,
                        max_price_currency=rules.max_price.currency,
                        latest_arrival_utc=rules.latest_arrival_utc,
                        allowed_modes_json=sorted(m.value for m in rules.allowed_modes),
                        buffer_minutes=rules.buffer_minutes,
                        created_at_utc=now,
                        updated_at_utc=now,
                    )
                )
            else:
                existing.flight_number = trip.flight_number
                existing.flight_date = trip.flight_date
                existing.origin = trip.origin
                existing.destination = trip.destination
                existing.scheduled_arrival_utc = trip.scheduled_arrival_utc
                existing.passenger_name = trip.passenger_name
                existing.linked_telegram_user_id = trip.linked_telegram_user_id
                existing.is_demo = trip.is_demo
                existing.session_id = trip.session_id
                existing.max_price_amount = rules.max_price.amount
                existing.max_price_currency = rules.max_price.currency
                existing.latest_arrival_utc = rules.latest_arrival_utc
                existing.allowed_modes_json = sorted(m.value for m in rules.allowed_modes)
                existing.buffer_minutes = rules.buffer_minutes
                existing.updated_at_utc = now

    def get_trip(self, trip_id: str) -> Trip | None:
        with self._session() as session:
            row = session.get(TripRow, trip_id)
            return _row_to_trip(row) if row is not None else None

    def list_demo_trips_for_session(self, session_id: str) -> list[Trip]:
        stmt = (
            select(TripRow)
            .where(TripRow.is_demo.is_(True), TripRow.session_id == session_id)
            .order_by(TripRow.created_at_utc.desc())
        )
        with self._session() as session:
            return [_row_to_trip(r) for r in session.scalars(stmt).all()]

    def get_user_rules(self, trip_id: str) -> UserRules | None:
        with self._session() as session:
            row = session.get(TripRow, trip_id)
            return _row_to_rules(row) if row is not None else None

    def update_user_rules(self, trip_id: str, rules: UserRules) -> None:
        with self._session() as session, session.begin():
            row = session.get(TripRow, trip_id)
            if row is None:
                raise DomainError(f"Unknown trip_id: {trip_id!r}")
            row.max_price_amount = rules.max_price.amount
            row.max_price_currency = rules.max_price.currency
            row.latest_arrival_utc = rules.latest_arrival_utc
            row.allowed_modes_json = sorted(m.value for m in rules.allowed_modes)
            row.buffer_minutes = rules.buffer_minutes
            row.updated_at_utc = datetime.now(UTC)

    def has_processed_event(self, event_id: str) -> bool:
        with self._session() as session:
            return session.get(ProcessedEventRow, event_id) is not None

    def get_disruption_by_natural_key(
        self,
        trip_id: str,
        flight_number: str,
        flight_date: date,
    ) -> Disruption | None:
        stmt = select(DisruptionRow).where(
            DisruptionRow.trip_id == trip_id,
            DisruptionRow.flight_number == flight_number.strip().upper(),
            DisruptionRow.flight_date == flight_date,
        )
        with self._session() as session:
            row = session.scalar(stmt)
            return _row_to_disruption(row) if row is not None else None

    def get_disruption(self, disruption_id: str) -> Disruption | None:
        with self._session() as session:
            row = session.get(DisruptionRow, disruption_id)
            return _row_to_disruption(row) if row is not None else None

    def create_disruption_with_booking(
        self,
        disruption: Disruption,
        booking: Booking,
        audit_event: AuditEvent,
        *,
        outbox_events: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None:
        try:
            with self._session() as session, session.begin():
                session.add(
                    ProcessedEventRow(
                        event_id=disruption.event_id,
                        trip_id=disruption.trip_id,
                        processed_at_utc=disruption.detected_at_utc,
                    )
                )
                session.flush()

                session.add(
                    DisruptionRow(
                        disruption_id=disruption.disruption_id,
                        trip_id=disruption.trip_id,
                        flight_number=disruption.flight_number,
                        flight_date=disruption.flight_date,
                        event_id=disruption.event_id,
                        reason=disruption.reason,
                        detected_at_utc=disruption.detected_at_utc,
                    )
                )
                session.flush()

                session.add(
                    BookingRow(
                        booking_id=booking.booking_id,
                        disruption_id=booking.disruption_id,
                        trip_id=booking.trip_id,
                        user_id=booking.user_id,
                        idempotency_key=booking.idempotency_key,
                        attempt_number=booking.attempt_number,
                        previous_booking_id=booking.previous_booking_id,
                        created_at_utc=booking.created_at_utc,
                        **_booking_values(booking),
                    )
                )
                session.add(_audit_row(audit_event))
                for ev_type, payload in outbox_events or []:
                    session.add(
                        _outbox_row(
                            ev_type,
                            payload,
                            now=disruption.detected_at_utc,
                            dedupe_key=f"{ev_type}:{booking.booking_id}",
                        )
                    )
        except IntegrityError as exc:
            msg = str(exc.orig).lower()
            if "processed_events" in msg or "uq_disruptions_event_id" in msg:
                raise DuplicateEventError(
                    f"Event {disruption.event_id!r} already processed"
                ) from exc
            if "uq_disruptions_trip_flight_date" in msg:
                raise DuplicateDisruptionError(
                    f"Disruption already exists for {disruption.natural_key!r}"
                ) from exc
            if "uq_one_active_booking_per_disruption" in msg:
                raise ActiveBookingExistsError(
                    f"Active booking already exists for disruption {disruption.disruption_id!r}"
                ) from exc
            raise

    def create_booking(
        self,
        booking: Booking,
        audit_event: AuditEvent,
        *,
        outbox_events: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None:
        try:
            with self._session() as session, session.begin():
                # Lock parent disruption row to serialize retry creation checks.
                parent = session.scalar(
                    select(DisruptionRow)
                    .where(DisruptionRow.disruption_id == booking.disruption_id)
                    .with_for_update()
                )
                if parent is None:
                    raise DomainError(f"Unknown disruption_id: {booking.disruption_id!r}")

                blocked = session.scalar(
                    select(BookingRow.state).where(
                        BookingRow.disruption_id == booking.disruption_id,
                        BookingRow.state.in_([s.value for s in NON_REBOOKABLE_STATES]),
                    )
                )
                if blocked is not None:
                    raise ActiveBookingExistsError(
                        "Cannot create a new booking while an attempt is active, "
                        f"UNKNOWN, or CONFIRMED (found {blocked})"
                    )

                session.add(
                    BookingRow(
                        booking_id=booking.booking_id,
                        disruption_id=booking.disruption_id,
                        trip_id=booking.trip_id,
                        user_id=booking.user_id,
                        idempotency_key=booking.idempotency_key,
                        attempt_number=booking.attempt_number,
                        previous_booking_id=booking.previous_booking_id,
                        created_at_utc=booking.created_at_utc,
                        **_booking_values(booking),
                    )
                )
                session.add(_audit_row(audit_event))
                for ev_type, payload in outbox_events or []:
                    session.add(
                        _outbox_row(
                            ev_type,
                            payload,
                            now=booking.created_at_utc,
                            dedupe_key=f"{ev_type}:{booking.booking_id}",
                        )
                    )
                session.flush()
        except IntegrityError as exc:
            msg = str(exc.orig).lower()
            if (
                "uq_one_active_booking_per_disruption" in msg
                or "uq_bookings_disruption_attempt" in msg
            ):
                raise ActiveBookingExistsError(
                    "Concurrent active booking conflict for disruption"
                ) from exc
            raise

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
        conditions = [
            BookingRow.booking_id == booking_id,
            or_(
                BookingRow.lease_expires_at_utc.is_(None),
                BookingRow.lease_expires_at_utc <= now,
                BookingRow.lease_owner == owner,
            ),
        ]
        if expected_states is not None:
            conditions.append(BookingRow.state.in_([s.value for s in expected_states]))

        stmt = (
            update(BookingRow)
            .where(and_(*conditions))
            .values(
                lease_owner=owner,
                lease_expires_at_utc=expires,
                version=BookingRow.version + 1,
            )
            .returning(BookingRow)
        )
        with self._session() as session, session.begin():
            row = session.scalar(stmt)
            return _row_to_booking(row) if row is not None else None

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
        stmt = (
            update(BookingRow)
            .where(BookingRow.booking_id == booking_id, BookingRow.lease_owner == owner)
            .values(lease_expires_at_utc=expires)
        )
        with self._session() as session, session.begin():
            result = session.execute(stmt)
            return result.rowcount == 1

    def release_booking_lease(self, booking_id: str, *, owner: str) -> None:
        stmt = (
            update(BookingRow)
            .where(BookingRow.booking_id == booking_id, BookingRow.lease_owner == owner)
            .values(
                lease_owner=None,
                lease_expires_at_utc=None,
                version=BookingRow.version + 1,
            )
        )
        with self._session() as session, session.begin():
            session.execute(stmt)

    def get_booking(self, booking_id: str) -> Booking | None:
        with self._session() as session:
            row = session.get(BookingRow, booking_id)
            return _row_to_booking(row) if row is not None else None

    def get_active_booking_for_disruption(self, disruption_id: str) -> Booking | None:
        active_vals = [
            BookingState.DETECTED.value,
            BookingState.SEARCHED.value,
            BookingState.APPROVED.value,
            BookingState.PAYMENT_HELD.value,
            BookingState.BOOKING.value,
            BookingState.UNKNOWN.value,
        ]
        stmt = select(BookingRow).where(
            BookingRow.disruption_id == disruption_id,
            BookingRow.state.in_(active_vals),
        )
        with self._session() as session:
            row = session.scalar(stmt)
            return _row_to_booking(row) if row is not None else None

    def list_bookings_for_disruption(self, disruption_id: str) -> list[Booking]:
        stmt = (
            select(BookingRow)
            .where(BookingRow.disruption_id == disruption_id)
            .order_by(BookingRow.attempt_number.asc(), BookingRow.created_at_utc.asc())
        )
        with self._session() as session:
            return [_row_to_booking(r) for r in session.scalars(stmt).all()]

    def list_bookings_for_trip(self, trip_id: str) -> list[Booking]:
        stmt = (
            select(BookingRow)
            .where(BookingRow.trip_id == trip_id)
            .order_by(BookingRow.created_at_utc.asc(), BookingRow.attempt_number.asc())
        )
        with self._session() as session:
            return [_row_to_booking(r) for r in session.scalars(stmt).all()]

    def list_bookings_in_states(self, states: set[BookingState]) -> list[Booking]:
        if not states:
            return []
        stmt = (
            select(BookingRow)
            .where(BookingRow.state.in_([s.value for s in states]))
            .order_by(BookingRow.updated_at_utc.asc())
        )
        with self._session() as session:
            return [_row_to_booking(r) for r in session.scalars(stmt).all()]

    def list_pending_settlement_bookings(self) -> list[Booking]:
        stmt = (
            select(BookingRow)
            .where(
                BookingRow.manual_review_required.is_(False),
                or_(
                    and_(
                        BookingRow.state == BookingState.CONFIRMED.value,
                        BookingRow.payment_status == PaymentStatus.HELD.value,
                    ),
                    and_(
                        BookingRow.state == BookingState.FAILED.value,
                        BookingRow.payment_status.in_(
                            [PaymentStatus.HELD.value, PaymentStatus.CAPTURED.value]
                        ),
                    ),
                ),
            )
            .order_by(BookingRow.updated_at_utc.asc())
        )
        with self._session() as session:
            return [_row_to_booking(r) for r in session.scalars(stmt).all()]

    def list_stale_in_states(
        self,
        states: set[BookingState],
        cutoff_utc: datetime,
    ) -> list[Booking]:
        if not states:
            return []
        cutoff = ensure_utc(cutoff_utc)
        stamp = case(
            (
                and_(
                    BookingRow.state == BookingState.BOOKING.value,
                    BookingRow.booking_started_at_utc.is_not(None),
                ),
                BookingRow.booking_started_at_utc,
            ),
            else_=BookingRow.updated_at_utc,
        )
        stmt = select(BookingRow).where(
            BookingRow.state.in_([s.value for s in states]),
            stamp <= cutoff,
        )
        with self._session() as session:
            return [_row_to_booking(r) for r in session.scalars(stmt).all()]

    def list_stale_bookings(self, cutoff_utc: datetime) -> list[Booking]:
        cutoff = ensure_utc(cutoff_utc)
        stmt = select(BookingRow).where(
            BookingRow.state == BookingState.BOOKING.value,
            BookingRow.booking_started_at_utc.is_not(None),
            BookingRow.booking_started_at_utc <= cutoff,
        )
        with self._session() as session:
            return [_row_to_booking(r) for r in session.scalars(stmt).all()]

    def save_booking(
        self,
        booking: Booking,
        *,
        expected_version: int,
        audit_event: AuditEvent | None = None,
        lease_owner: str | None = None,
    ) -> None:
        conditions = [
            BookingRow.booking_id == booking.booking_id,
            BookingRow.version == expected_version,
        ]
        if lease_owner is not None:
            conditions.append(BookingRow.lease_owner == lease_owner)

        stmt = update(BookingRow).where(and_(*conditions)).values(**_booking_values(booking))
        try:
            with self._session() as session, session.begin():
                result = session.execute(stmt)
                if result.rowcount != 1:
                    raise BookingConflictError(
                        f"CAS conflict updating booking {booking.booking_id!r} "
                        f"(expected version={expected_version}, lease_owner={lease_owner!r})"
                    )
                if audit_event is not None:
                    session.add(_audit_row(audit_event))
        except IntegrityError as exc:
            if "uq_one_active_booking_per_disruption" in str(exc.orig).lower():
                raise ActiveBookingExistsError(
                    "Only one active booking is allowed per disruption"
                ) from exc
            raise

    def append_audit_event(self, audit_event: AuditEvent) -> None:
        with self._session() as session, session.begin():
            session.add(_audit_row(audit_event))

    def list_timeline(self, trip_id: str) -> list[AuditEvent]:
        stmt = (
            select(AuditEventRow)
            .where(AuditEventRow.trip_id == trip_id)
            .order_by(AuditEventRow.seq.asc())
        )
        with self._session() as session:
            return [_row_to_audit(r) for r in session.scalars(stmt).all()]

    def enqueue_outbox(
        self,
        event_type: str,
        payload: dict[str, object],
        *,
        dedupe_key: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
        with self._session() as session, session.begin():
            session.add(_outbox_row(event_type, payload, now=now, dedupe_key=dedupe_key))

    def list_outbox_events(self, *, status: str | None = None) -> list[dict[str, Any]]:
        stmt = select(OutboxEventRow).order_by(OutboxEventRow.created_at_utc.asc())
        if status is not None:
            stmt = stmt.where(OutboxEventRow.status == status)
        with self._session() as session:
            return [
                {
                    "outbox_id": r.outbox_id,
                    "event_type": r.event_type,
                    "payload": dict(r.payload_json),
                    "status": r.status,
                    "attempts": r.attempts,
                    "dedupe_key": r.dedupe_key,
                }
                for r in session.scalars(stmt).all()
            ]


class PostgresOutboxRelay:
    """Publishes pending Postgres outbox rows to Redis with FOR UPDATE SKIP LOCKED."""

    def __init__(self, engine: Engine, queue: Any, *, relay_id: str | None = None) -> None:
        self._session_factory = sessionmaker(engine, expire_on_commit=False)
        self._queue = queue
        self._relay_id = relay_id or f"relay_{uuid4().hex[:8]}"

    def publish_pending(
        self,
        *,
        batch_size: int = 50,
        lock_ttl_seconds: int = 30,
        now_utc: datetime | None = None,
    ) -> int:
        now = ensure_utc(now_utc or datetime.now(UTC))
        lock_until = now + timedelta(seconds=lock_ttl_seconds)
        claimed: list[tuple[str, str, dict[str, Any], int]] = []

        with self._session_factory() as session, session.begin():
            rows = (
                session.scalars(
                    select(OutboxEventRow)
                    .where(
                        OutboxEventRow.status == "PENDING",
                        OutboxEventRow.available_at_utc <= now,
                        or_(
                            OutboxEventRow.locked_until_utc.is_(None),
                            OutboxEventRow.locked_until_utc <= now,
                        ),
                    )
                    .order_by(OutboxEventRow.created_at_utc.asc())
                    .limit(batch_size)
                    .with_for_update(skip_locked=True)
                )
                .all()
            )
            for row in rows:
                row.locked_by = self._relay_id
                row.locked_until_utc = lock_until
                claimed.append(
                    (row.outbox_id, row.event_type, dict(row.payload_json), row.attempts)
                )

        published = 0
        for outbox_id, event_type, payload, attempts in claimed:
            job = {"outbox_id": outbox_id, "event_type": event_type, "payload": payload}
            try:
                self._queue.enqueue(job)
            except Exception as exc:
                with self._session_factory() as session, session.begin():
                    session.execute(
                        update(OutboxEventRow)
                        .where(OutboxEventRow.outbox_id == outbox_id)
                        .values(
                            attempts=attempts + 1,
                            last_error=str(exc),
                            locked_by=None,
                            locked_until_utc=None,
                            available_at_utc=now + timedelta(seconds=min(300, 2 ** (attempts + 1))),
                        )
                    )
                continue

            with self._session_factory() as session, session.begin():
                session.execute(
                    update(OutboxEventRow)
                    .where(OutboxEventRow.outbox_id == outbox_id)
                    .values(
                        status="PUBLISHED",
                        published_at_utc=datetime.now(UTC),
                        locked_by=None,
                        locked_until_utc=None,
                        last_error=None,
                    )
                )
            published += 1
        return published
