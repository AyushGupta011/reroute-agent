"""Approve, re-check, persist payment refs, persist BOOKING, and book with lease + CAS."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from app.domain.errors import (
    BookingConflictError,
    DemoApprovalNotAllowedError,
    UnauthorizedApprovalError,
    ValidationError,
)
from app.domain.models import (
    ApprovalChannel,
    AuditEvent,
    Booking,
    Option,
    PaymentStatus,
    TravelMode,
    Trip,
)
from app.domain.money import FxRates
from app.domain.states import BookingState
from app.ports.bus_provider import BusProviderPort
from app.ports.clock import ClockPort
from app.ports.flight_provider import FlightProviderPort
from app.ports.notifier import NotifierPort
from app.ports.payments import PaymentsPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.ports.results import BookingAttemptResult, BookingOutcome, PaymentResult
from app.usecases.provider_registry import ProviderRegistry
from app.usecases.search_options import search_options

BookStatus = Literal[
    "confirmed",
    "failed",
    "unknown",
    "pending_recovery",
    "expired",
    "price_changed",
    "option_unavailable",
    "already_processed",
    "conflict",
    "not_approvable",
]


@dataclass(frozen=True, slots=True)
class BookOptionResult:
    status: BookStatus
    booking: Booking
    detail: str | None = None


def authorize_user_action(
    *,
    trip: Trip,
    channel: ApprovalChannel,
    actor_id: str,
    session_id: str | None,
    registry: ProviderRegistry,
    selected_option: Option | None = None,
) -> None:
    if channel is ApprovalChannel.DEMO_WEB:
        if not registry.config.demo_mode:
            raise DemoApprovalNotAllowedError("Web approval is disabled outside demo mode")
        if not trip.is_demo:
            raise DemoApprovalNotAllowedError("Web approval is allowed only for demo trips")
        if not trip.session_id or not session_id or session_id != trip.session_id:
            raise DemoApprovalNotAllowedError(
                "Web approval requires a matching demo visitor session"
            )
        registry.assert_demo_web_providers_fake(selected_option)
        return

    if channel is ApprovalChannel.TELEGRAM:
        if not trip.linked_telegram_user_id or actor_id != trip.linked_telegram_user_id:
            raise UnauthorizedApprovalError(
                "Only the linked Telegram user may approve this booking"
            )
        return

    raise UnauthorizedApprovalError(f"Unsupported approval channel: {channel!r}")


def _call_provider_book(
    provider: FlightProviderPort | BusProviderPort,
    option: Option,
    trip: Trip,
    idempotency_key: str,
) -> BookingAttemptResult:
    try:
        if option.mode is TravelMode.FLIGHT:
            return provider.book_flight(option, trip, idempotency_key=idempotency_key)  # type: ignore[union-attr]
        return provider.book_bus(option, trip, idempotency_key=idempotency_key)  # type: ignore[union-attr]
    except TimeoutError as exc:
        return BookingAttemptResult(
            outcome=BookingOutcome.UNKNOWN,
            error_message=f"Provider timeout: {exc}",
        )
    except Exception as exc:
        # Ambiguous error after sending a booking request must NOT be assumed failed.
        return BookingAttemptResult(
            outcome=BookingOutcome.UNKNOWN,
            error_message=f"Ambiguous provider error: {exc}",
        )


def _classify_unclaimed(booking: Booking, option_id: str, now) -> BookOptionResult:
    if booking.state in {
        BookingState.APPROVED,
        BookingState.PAYMENT_HELD,
        BookingState.BOOKING,
        BookingState.CONFIRMED,
        BookingState.UNKNOWN,
    }:
        if booking.selected_option is not None and booking.selected_option.option_id == option_id:
            return BookOptionResult(
                status="already_processed",
                booking=booking,
                detail=f"Booking is already in state {booking.state.value}",
            )
        return BookOptionResult(
            status="conflict",
            booking=booking,
            detail="Another option is already active or confirmed for this disruption",
        )
    if booking.state is BookingState.EXPIRED:
        return BookOptionResult(
            status="expired", booking=booking, detail="Approval already expired"
        )
    if booking.state is BookingState.SEARCHED and booking.has_active_lease(now):
        return BookOptionResult(
            status="conflict",
            booking=booking,
            detail="Booking is currently leased by another worker",
        )
    return BookOptionResult(
        status="not_approvable",
        booking=booking,
        detail=f"Booking in state {booking.state.value} cannot be approved",
    )


def book_option(
    *,
    booking_id: str,
    option_id: str,
    channel: ApprovalChannel,
    actor_id: str,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    payments: PaymentsPort,
    notifier: NotifierPort,
    clock: ClockPort,
    session_id: str | None = None,
    fx_rates: FxRates | None = None,
    preference_parser: PreferenceParserPort | None = None,
    worker_id: str | None = None,
) -> BookOptionResult:
    """Execute user approval and safe single-provider booking workflow with lease + CAS."""
    initial = repo.get_booking(booking_id)
    if initial is None:
        raise ValidationError(f"Booking not found: {booking_id!r}")
    trip = repo.get_trip(initial.trip_id)
    rules = repo.get_user_rules(initial.trip_id)
    if trip is None or rules is None:
        raise ValidationError(f"Trip or rules not found for booking {booking_id!r}")

    authorize_user_action(
        trip=trip,
        channel=channel,
        actor_id=actor_id,
        session_id=session_id,
        registry=registry,
    )

    now = clock.now_utc()
    if initial.state is not BookingState.SEARCHED:
        return _classify_unclaimed(initial, option_id, now)

    selected_preview = next(
        (opt for opt in initial.available_options if opt.option_id == option_id),
        None,
    )
    if selected_preview is None:
        raise ValidationError(f"Option {option_id!r} is not among the offered options")

    # Enforce fake-only for demo web approval and config-driven provider BEFORE leasing/holding.
    if channel is ApprovalChannel.DEMO_WEB:
        registry.assert_demo_web_providers_fake(selected_preview)
    provider = registry.assert_provider_matches(selected_preview)

    rates = fx_rates if fx_rates is not None else FxRates()
    old_converted = rates.convert(selected_preview.price, rules.max_price.currency)

    owner = worker_id or f"worker_{uuid4().hex[:8]}"
    leased = repo.claim_booking_lease(
        booking_id,
        owner=owner,
        now_utc=now,
        lease_ttl_seconds=registry.config.lease_ttl_seconds,
        expected_states={BookingState.SEARCHED},
    )
    if leased is None:
        latest = repo.get_booking(booking_id) or initial
        return _classify_unclaimed(latest, option_id, clock.now_utc())

    try:
        booking = leased
        now = clock.now_utc()
        if booking.approval_expires_at_utc is None or now >= booking.approval_expires_at_utc:
            expired = booking.transition(BookingState.EXPIRED, now_utc=now)
            repo.save_booking(
                expired,
                expected_version=booking.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=booking.disruption_id,
                    booking_id=booking.booking_id,
                    event_type="APPROVAL_EXPIRED",
                    from_state=BookingState.SEARCHED,
                    to_state=BookingState.EXPIRED,
                    actor=actor_id,
                    occurred_at_utc=now,
                    payload={"attempted_option_id": option_id},
                ),
            )
            notifier.send_expired(trip, expired)
            return BookOptionResult(
                status="expired", booking=expired, detail="Approval window expired"
            )

        selected_option = next(
            (opt for opt in booking.available_options if opt.option_id == option_id),
            None,
        )
        if selected_option is None:
            raise ValidationError(f"Option {option_id!r} is not among the offered options")

        approved = booking.transition(
            BookingState.APPROVED,
            now_utc=now,
            selected_option=selected_option,
            provider_name=provider.provider_name,
            quoted_price=selected_option.price,
            approval_channel=channel,
            approved_at_utc=now,
            approved_by=actor_id,
        )
        repo.save_booking(
            approved,
            expected_version=booking.version,
            lease_owner=owner,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=trip.trip_id,
                disruption_id=booking.disruption_id,
                booking_id=booking.booking_id,
                event_type="OPTION_APPROVED",
                from_state=BookingState.SEARCHED,
                to_state=BookingState.APPROVED,
                actor=actor_id,
                occurred_at_utc=now,
                payload={
                    "option_id": selected_option.option_id,
                    "provider": provider.provider_name,
                    "channel": channel.value,
                    "quoted_price": str(selected_option.price),
                    "lease_owner": owner,
                },
            ),
        )

        # Re-check expiry immediately prior to payment hold (covers delayed execution).
        check_now = clock.now_utc()
        if (
            approved.approval_expires_at_utc is not None
            and check_now >= approved.approval_expires_at_utc
        ):
            expired = approved.transition(BookingState.EXPIRED, now_utc=check_now)
            repo.save_booking(
                expired,
                expected_version=approved.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=approved.disruption_id,
                    booking_id=approved.booking_id,
                    event_type="APPROVAL_EXPIRED",
                    from_state=BookingState.APPROVED,
                    to_state=BookingState.EXPIRED,
                    actor="system:book_option",
                    occurred_at_utc=check_now,
                ),
            )
            notifier.send_expired(trip, expired)
            return BookOptionResult(
                status="expired", booking=expired, detail="Approval expired before hold"
            )

        # Mandatory re-check of price and availability BEFORE holding payment or booking.
        recheck = provider.recheck_offer(selected_option, trip)
        if (
            not recheck.available
            or recheck.option is None
            or recheck.option.seats_available <= 0
        ):
            updated_booking, _ = search_options(
                booking=approved,
                trip=trip,
                rules=rules,
                repo=repo,
                registry=registry,
                notifier=notifier,
                clock=clock,
                fx_rates=rates,
                preference_parser=preference_parser,
                exclude_option_ids={selected_option.option_id},
                reprompt_kind="option_unavailable",
                gone_option=selected_option,
                actor="system:recheck",
                lease_owner=owner,
            )
            return BookOptionResult(
                status="option_unavailable",
                booking=updated_booking,
                detail=recheck.reason or "Selected option is no longer available",
            )

        fresh_option = recheck.option
        new_converted = rates.convert(fresh_option.price, rules.max_price.currency)
        if new_converted > old_converted:
            updated_booking, _ = search_options(
                booking=approved,
                trip=trip,
                rules=rules,
                repo=repo,
                registry=registry,
                notifier=notifier,
                clock=clock,
                fx_rates=rates,
                preference_parser=preference_parser,
                price_overrides={fresh_option.option_id: fresh_option},
                reprompt_kind="price_change",
                old_price=selected_option.price,
                new_price=fresh_option.price,
                actor="system:recheck",
                lease_owner=owner,
            )
            return BookOptionResult(
                status="price_changed",
                booking=updated_booking,
                detail=f"Price rose from {selected_option.price} to {fresh_option.price}",
            )

        # Persist durable payment_hold_ref BEFORE calling payments.hold().
        hold_init_now = clock.now_utc()
        payment_hold_ref = approved.payment_hold_ref or f"pay_hold_{approved.idempotency_key}"
        approved_with_hold_ref = approved.with_update(
            now_utc=hold_init_now,
            payment_hold_ref=payment_hold_ref,
        )
        repo.save_booking(
            approved_with_hold_ref,
            expected_version=approved.version,
            lease_owner=owner,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=trip.trip_id,
                disruption_id=approved.disruption_id,
                booking_id=approved.booking_id,
                event_type="PAYMENT_HOLD_INITIATED",
                from_state=BookingState.APPROVED,
                to_state=BookingState.APPROVED,
                actor="system:payments",
                occurred_at_utc=hold_init_now,
                payload={"payment_hold_ref": payment_hold_ref, "amount": str(fresh_option.price)},
            ),
        )

        try:
            hold_result = payments.hold(
                idempotency_key=payment_hold_ref,
                amount=fresh_option.price,
                user_id=trip.user_id,
            )
        except Exception as exc:
            # Ambiguous response: keep in APPROVED with payment_hold_ref saved
            # so recovery checks payment status after lease expires.
            err = f"Payment hold outcome ambiguous: {exc}"
            repo.append_audit_event(
                AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=approved_with_hold_ref.disruption_id,
                    booking_id=approved_with_hold_ref.booking_id,
                    event_type="PAYMENT_HOLD_AMBIGUOUS",
                    from_state=BookingState.APPROVED,
                    to_state=BookingState.APPROVED,
                    actor="system:payments",
                    occurred_at_utc=clock.now_utc(),
                    payload={"payment_hold_ref": payment_hold_ref, "error": err},
                )
            )
            return BookOptionResult(
                status="pending_recovery",
                booking=approved_with_hold_ref,
                detail=err,
            )

        hold_now = clock.now_utc()
        if not hold_result.success or not hold_result.payment_ref:
            failed = approved_with_hold_ref.transition(
                BookingState.FAILED,
                now_utc=hold_now,
                last_error=hold_result.error_message or "Simulated payment hold failed",
            )
            repo.save_booking(
                failed,
                expected_version=approved_with_hold_ref.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=failed.disruption_id,
                    booking_id=failed.booking_id,
                    event_type="PAYMENT_HOLD_FAILED",
                    from_state=BookingState.APPROVED,
                    to_state=BookingState.FAILED,
                    actor="system:payments",
                    occurred_at_utc=hold_now,
                    payload={"error": failed.last_error, "payment_hold_ref": payment_hold_ref},
                ),
            )
            notifier.send_booking_failed(trip, failed, failed.last_error or "Payment hold failed")
            return BookOptionResult(status="failed", booking=failed, detail=failed.last_error)

        price_drop_note = (
            {"price_dropped_from": str(selected_option.price)}
            if new_converted < old_converted
            else {}
        )
        held = approved_with_hold_ref.transition(
            BookingState.PAYMENT_HELD,
            now_utc=hold_now,
            selected_option=fresh_option,
            quoted_price=fresh_option.price,
            payment_status=PaymentStatus.HELD,
            payment_ref=hold_result.payment_ref,
        )
        repo.save_booking(
            held,
            expected_version=approved_with_hold_ref.version,
            lease_owner=owner,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=trip.trip_id,
                disruption_id=held.disruption_id,
                booking_id=held.booking_id,
                event_type="PAYMENT_HELD",
                from_state=BookingState.APPROVED,
                to_state=BookingState.PAYMENT_HELD,
                actor="system:payments",
                occurred_at_utc=hold_now,
                payload={
                    "payment_ref": hold_result.payment_ref,
                    "payment_hold_ref": payment_hold_ref,
                    "amount": str(fresh_option.price),
                    **price_drop_note,
                },
            ),
        )

        # Persist BOOKING state with durable idempotency_key BEFORE calling the provider.
        booking_start_now = clock.now_utc()
        in_flight = held.transition(
            BookingState.BOOKING,
            now_utc=booking_start_now,
            booking_started_at_utc=booking_start_now,
        )
        repo.save_booking(
            in_flight,
            expected_version=held.version,
            lease_owner=owner,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=trip.trip_id,
                disruption_id=in_flight.disruption_id,
                booking_id=in_flight.booking_id,
                event_type="BOOKING_STARTED",
                from_state=BookingState.PAYMENT_HELD,
                to_state=BookingState.BOOKING,
                actor="system:book_option",
                occurred_at_utc=booking_start_now,
                payload={
                    "idempotency_key": in_flight.idempotency_key,
                    "provider": provider.provider_name,
                    "option_id": fresh_option.option_id,
                },
            ),
        )

        # Single configured provider call — never falls back to another provider.
        # Renew lease in the background while a slow provider call is in flight.
        stop_renew = threading.Event()
        renew_interval = max(0.2, registry.config.lease_ttl_seconds / 3.0)

        def _renew_loop() -> None:
            while not stop_renew.wait(renew_interval):
                with contextlib.suppress(Exception):
                    repo.renew_booking_lease(
                        in_flight.booking_id,
                        owner=owner,
                        now_utc=clock.now_utc(),
                        lease_ttl_seconds=registry.config.lease_ttl_seconds,
                    )

        renew_thread = threading.Thread(target=_renew_loop, daemon=True)
        renew_thread.start()
        try:
            attempt = _call_provider_book(
                provider, fresh_option, trip, in_flight.idempotency_key
            )
        finally:
            stop_renew.set()
            renew_thread.join(timeout=1.0)
        finish_now = clock.now_utc()

        if attempt.outcome is BookingOutcome.CONFIRMED:
            # Persist payment_capture_ref BEFORE calling payments.capture().
            capture_ref = in_flight.payment_capture_ref or f"pay_cap_{in_flight.idempotency_key}"
            capturing = in_flight.with_update(
                now_utc=finish_now,
                provider_booking_ref=attempt.provider_booking_ref,
                payment_capture_ref=capture_ref,
            )
            repo.save_booking(
                capturing,
                expected_version=in_flight.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=capturing.disruption_id,
                    booking_id=capturing.booking_id,
                    event_type="PAYMENT_CAPTURE_INITIATED",
                    from_state=BookingState.BOOKING,
                    to_state=BookingState.BOOKING,
                    actor="system:payments",
                    occurred_at_utc=finish_now,
                    payload={"payment_capture_ref": capture_ref},
                ),
            )
            try:
                capture_res = payments.capture(
                    payment_ref=capturing.payment_ref or "",
                    idempotency_key=capture_ref,
                )
            except Exception as exc:
                capture_res = PaymentResult(
                    success=False, status=PaymentStatus.HELD, error_message=str(exc)
                )
            done_now = clock.now_utc()
            confirmed = capturing.transition(
                BookingState.CONFIRMED,
                now_utc=done_now,
                provider_booking_ref=attempt.provider_booking_ref,
                payment_status=(
                    PaymentStatus.CAPTURED if capture_res.success else PaymentStatus.HELD
                ),
            )
            repo.save_booking(
                confirmed,
                expected_version=capturing.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=confirmed.disruption_id,
                    booking_id=confirmed.booking_id,
                    event_type="BOOKING_CONFIRMED",
                    from_state=BookingState.BOOKING,
                    to_state=BookingState.CONFIRMED,
                    actor=f"provider:{provider.provider_name}",
                    occurred_at_utc=done_now,
                    payload={
                        "provider_booking_ref": attempt.provider_booking_ref,
                        "payment_capture_ref": capture_ref,
                        "payment_status": confirmed.payment_status.value,
                    },
                ),
            )
            notifier.send_booking_confirmed(trip, confirmed)
            return BookOptionResult(
                status="confirmed",
                booking=confirmed,
                detail=attempt.provider_booking_ref,
            )

        if attempt.outcome is BookingOutcome.FAILED:
            reason = attempt.error_message or "Provider rejected booking"
            # Persist payment_release_ref BEFORE calling payments.release().
            release_ref = in_flight.payment_release_ref or f"pay_rel_{in_flight.idempotency_key}"
            releasing = in_flight.with_update(
                now_utc=finish_now,
                payment_release_ref=release_ref,
                last_error=reason,
            )
            repo.save_booking(
                releasing,
                expected_version=in_flight.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=releasing.disruption_id,
                    booking_id=releasing.booking_id,
                    event_type="PAYMENT_RELEASE_INITIATED",
                    from_state=BookingState.BOOKING,
                    to_state=BookingState.BOOKING,
                    actor="system:payments",
                    occurred_at_utc=finish_now,
                    payload={"payment_release_ref": release_ref, "reason": reason},
                ),
            )
            try:
                release_res = payments.release(
                    payment_ref=releasing.payment_ref or "",
                    idempotency_key=release_ref,
                    reason=reason,
                )
            except Exception as exc:
                release_res = PaymentResult(
                    success=False, status=PaymentStatus.HELD, error_message=str(exc)
                )
            done_now = clock.now_utc()
            failed = releasing.transition(
                BookingState.FAILED,
                now_utc=done_now,
                payment_status=(
                    release_res.status if release_res.success else PaymentStatus.HELD
                ),
                last_error=reason,
            )
            repo.save_booking(
                failed,
                expected_version=releasing.version,
                lease_owner=owner,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=trip.trip_id,
                    disruption_id=failed.disruption_id,
                    booking_id=failed.booking_id,
                    event_type="BOOKING_FAILED",
                    from_state=BookingState.BOOKING,
                    to_state=BookingState.FAILED,
                    actor=f"provider:{provider.provider_name}",
                    occurred_at_utc=done_now,
                    payload={
                        "error": reason,
                        "payment_release_ref": release_ref,
                        "payment_status": failed.payment_status.value,
                    },
                ),
            )
            notifier.send_booking_failed(trip, failed, reason)
            return BookOptionResult(status="failed", booking=failed, detail=reason)

        # UNKNOWN outcome (timeout or ambiguous error): keep payment HELD until reconciled!
        error_detail = attempt.error_message or "Provider outcome unknown"
        unknown = in_flight.transition(
            BookingState.UNKNOWN,
            now_utc=finish_now,
            last_error=error_detail,
        )
        repo.save_booking(
            unknown,
            expected_version=in_flight.version,
            lease_owner=owner,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=trip.trip_id,
                disruption_id=unknown.disruption_id,
                booking_id=unknown.booking_id,
                event_type="BOOKING_UNKNOWN",
                from_state=BookingState.BOOKING,
                to_state=BookingState.UNKNOWN,
                actor=f"provider:{provider.provider_name}",
                occurred_at_utc=finish_now,
                payload={
                    "error": error_detail,
                    "payment_status": unknown.payment_status.value,
                    "idempotency_key": unknown.idempotency_key,
                },
            ),
        )
        notifier.send_booking_unknown(trip, unknown)
        return BookOptionResult(status="unknown", booking=unknown, detail=error_detail)
    except BookingConflictError:
        latest = repo.get_booking(booking_id) or leased
        return _classify_unclaimed(latest, option_id, clock.now_utc())
    finally:
        repo.release_booking_lease(booking_id, owner=owner)
