"""Expiry sweep, stale APPROVED/PAYMENT_HELD/BOOKING recovery, and UNKNOWN reconciliation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from app.domain.models import AuditEvent, Booking, PaymentStatus
from app.domain.states import BookingState
from app.ports.clock import ClockPort
from app.ports.notifier import NotifierPort
from app.ports.payments import PaymentsPort
from app.ports.repository import RepositoryPort
from app.ports.results import BookingLookupResult, LookupStatus, PaymentResult
from app.usecases.provider_registry import ProviderRegistry


@dataclass(frozen=True, slots=True)
class ReconciliationSummary:
    confirmed: int = 0
    failed: int = 0
    still_unknown: int = 0
    flagged_manual_review: int = 0


@dataclass(frozen=True, slots=True)
class StaleRecoverySummary:
    approved_expired: int = 0
    approved_failed: int = 0
    approved_hold_recovered_and_released: int = 0
    approved_manual_review: int = 0
    payment_held_released: int = 0
    payment_held_deferred: int = 0
    bookings_marked_unknown: int = 0


def expire_overdue_approvals(
    *,
    repo: RepositoryPort,
    notifier: NotifierPort,
    clock: ClockPort,
) -> int:
    """Move overdue SEARCHED (or APPROVED with no hold ref) bookings to EXPIRED.

    APPROVED bookings with a persisted payment_hold_ref are left to
    recover_stale_approved_bookings so payment status is verified first.
    """
    now = clock.now_utc()
    count = 0
    candidates = repo.list_bookings_in_states({BookingState.SEARCHED, BookingState.APPROVED})
    for booking in candidates:
        if booking.approval_expires_at_utc is None or now < booking.approval_expires_at_utc:
            continue
        if booking.state is BookingState.APPROVED and booking.payment_hold_ref is not None:
            continue
        trip = repo.get_trip(booking.trip_id)
        from_state = booking.state
        expired = booking.transition(BookingState.EXPIRED, now_utc=now)
        repo.save_booking(
            expired,
            expected_version=booking.version,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=booking.trip_id,
                disruption_id=booking.disruption_id,
                booking_id=booking.booking_id,
                event_type="APPROVAL_EXPIRED",
                from_state=from_state,
                to_state=BookingState.EXPIRED,
                actor="system:expiry_sweep",
                occurred_at_utc=now,
            ),
        )
        if trip is not None:
            notifier.send_expired(trip, expired)
        count += 1
    return count


def _release_payment_held_booking(
    booking: Booking,
    *,
    repo: RepositoryPort,
    payments: PaymentsPort,
    notifier: NotifierPort,
    clock: ClockPort,
    reason: str,
) -> bool:
    """Idempotently release a PAYMENT_HELD booking (provider was never called)."""
    now = clock.now_utc()
    release_ref = booking.payment_release_ref or f"pay_rel_{booking.idempotency_key}"
    current = booking
    if current.payment_release_ref is None:
        with_ref = current.with_update(now_utc=now, payment_release_ref=release_ref)
        repo.save_booking(
            with_ref,
            expected_version=current.version,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=current.trip_id,
                disruption_id=current.disruption_id,
                booking_id=current.booking_id,
                event_type="PAYMENT_RELEASE_INITIATED",
                from_state=BookingState.PAYMENT_HELD,
                to_state=BookingState.PAYMENT_HELD,
                actor="system:stale_recovery",
                occurred_at_utc=now,
                payload={"payment_release_ref": release_ref, "reason": reason},
            ),
        )
        current = with_ref

    try:
        release_res = payments.release(
            payment_ref=current.payment_ref or "",
            idempotency_key=release_ref,
            reason=reason,
        )
    except Exception as exc:
        repo.append_audit_event(
            AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=current.trip_id,
                disruption_id=current.disruption_id,
                booking_id=current.booking_id,
                event_type="STALE_PAYMENT_RELEASE_DEFERRED",
                from_state=BookingState.PAYMENT_HELD,
                to_state=BookingState.PAYMENT_HELD,
                actor="system:stale_recovery",
                occurred_at_utc=clock.now_utc(),
                payload={"payment_release_ref": release_ref, "error": str(exc)},
            )
        )
        return False

    if not release_res.success:
        repo.append_audit_event(
            AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=current.trip_id,
                disruption_id=current.disruption_id,
                booking_id=current.booking_id,
                event_type="STALE_PAYMENT_RELEASE_DEFERRED",
                from_state=BookingState.PAYMENT_HELD,
                to_state=BookingState.PAYMENT_HELD,
                actor="system:stale_recovery",
                occurred_at_utc=clock.now_utc(),
                payload={
                    "payment_release_ref": release_ref,
                    "error": release_res.error_message or "release failed",
                },
            )
        )
        return False

    done_now = clock.now_utc()
    failed = current.transition(
        BookingState.FAILED,
        now_utc=done_now,
        payment_status=release_res.status,
        last_error=reason,
    )
    repo.save_booking(
        failed,
        expected_version=current.version,
        audit_event=AuditEvent(
            event_id=f"aud_{uuid4().hex}",
            trip_id=failed.trip_id,
            disruption_id=failed.disruption_id,
            booking_id=failed.booking_id,
            event_type="STALE_PAYMENT_HELD_RELEASED",
            from_state=BookingState.PAYMENT_HELD,
            to_state=BookingState.FAILED,
            actor="system:stale_recovery",
            occurred_at_utc=done_now,
            payload={
                "payment_release_ref": release_ref,
                "payment_status": failed.payment_status.value,
                "reason": reason,
            },
        ),
    )
    trip = repo.get_trip(failed.trip_id)
    if trip is not None:
        notifier.send_booking_failed(trip, failed, reason)
    return True


def recover_stale_approved_bookings(
    *,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    payments: PaymentsPort,
    notifier: NotifierPort,
    clock: ClockPort,
) -> tuple[int, int, int, int]:
    """Recover stale APPROVED bookings by checking any pre-saved payment_hold_ref first."""
    now = clock.now_utc()
    cutoff = now - timedelta(seconds=registry.config.stale_booking_threshold_seconds)
    stale = repo.list_stale_in_states({BookingState.APPROVED}, cutoff)

    expired_count = 0
    failed_count = 0
    hold_recovered_count = 0
    manual_review_count = 0

    for booking in stale:
        if booking.manual_review_required:
            continue
        trip = repo.get_trip(booking.trip_id)
        is_expired = (
            booking.approval_expires_at_utc is not None
            and now >= booking.approval_expires_at_utc
        )

        if booking.payment_hold_ref is not None:
            try:
                pay_status = payments.get_payment_status(
                    idempotency_key=booking.payment_hold_ref,
                    payment_ref=booking.payment_ref,
                )
            except Exception as exc:
                repo.append_audit_event(
                    AuditEvent(
                        event_id=f"aud_{uuid4().hex}",
                        trip_id=booking.trip_id,
                        disruption_id=booking.disruption_id,
                        booking_id=booking.booking_id,
                        event_type="STALE_APPROVED_PAYMENT_LOOKUP_ERROR",
                        from_state=BookingState.APPROVED,
                        to_state=BookingState.APPROVED,
                        actor="system:stale_recovery",
                        occurred_at_utc=now,
                        payload={
                            "payment_hold_ref": booking.payment_hold_ref,
                            "error": str(exc),
                        },
                    )
                )
                continue

            if pay_status.status is PaymentStatus.HELD:
                held = booking.transition(
                    BookingState.PAYMENT_HELD,
                    now_utc=now,
                    payment_status=PaymentStatus.HELD,
                    payment_ref=pay_status.payment_ref or booking.payment_ref,
                )
                repo.save_booking(
                    held,
                    expected_version=booking.version,
                    audit_event=AuditEvent(
                        event_id=f"aud_{uuid4().hex}",
                        trip_id=held.trip_id,
                        disruption_id=held.disruption_id,
                        booking_id=held.booking_id,
                        event_type="STALE_APPROVED_RECOVERED_TO_PAYMENT_HELD",
                        from_state=BookingState.APPROVED,
                        to_state=BookingState.PAYMENT_HELD,
                        actor="system:stale_recovery",
                        occurred_at_utc=now,
                        payload={
                            "payment_hold_ref": held.payment_hold_ref,
                            "payment_ref": held.payment_ref,
                        },
                    ),
                )
                _release_payment_held_booking(
                    held,
                    repo=repo,
                    payments=payments,
                    notifier=notifier,
                    clock=clock,
                    reason="Stale APPROVED had payment held before provider call; hold released",
                )
                hold_recovered_count += 1
                continue

            if pay_status.status is PaymentStatus.CAPTURED:
                flagged = booking.with_update(
                    now_utc=now,
                    manual_review_required=True,
                    payment_ref=pay_status.payment_ref or booking.payment_ref,
                    payment_status=PaymentStatus.CAPTURED,
                    last_error="Unexpected captured payment on stale APPROVED booking",
                )
                repo.save_booking(
                    flagged,
                    expected_version=booking.version,
                    audit_event=AuditEvent(
                        event_id=f"aud_{uuid4().hex}",
                        trip_id=flagged.trip_id,
                        disruption_id=flagged.disruption_id,
                        booking_id=flagged.booking_id,
                        event_type="MANUAL_REVIEW_FLAGGED",
                        from_state=BookingState.APPROVED,
                        to_state=BookingState.APPROVED,
                        actor="system:stale_recovery",
                        occurred_at_utc=now,
                        payload={"reason": flagged.last_error},
                    ),
                )
                if trip is not None:
                    notifier.send_manual_review_required(trip, flagged)
                manual_review_count += 1
                continue

        if is_expired:
            expired = booking.transition(BookingState.EXPIRED, now_utc=now)
            repo.save_booking(
                expired,
                expected_version=booking.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=expired.trip_id,
                    disruption_id=expired.disruption_id,
                    booking_id=expired.booking_id,
                    event_type="APPROVAL_EXPIRED",
                    from_state=BookingState.APPROVED,
                    to_state=BookingState.EXPIRED,
                    actor="system:stale_recovery",
                    occurred_at_utc=now,
                ),
            )
            if trip is not None:
                notifier.send_expired(trip, expired)
            expired_count += 1
        else:
            reason = "Stale APPROVED booking recovered before payment hold"
            failed = booking.transition(
                BookingState.FAILED,
                now_utc=now,
                last_error=reason,
            )
            repo.save_booking(
                failed,
                expected_version=booking.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=failed.trip_id,
                    disruption_id=failed.disruption_id,
                    booking_id=failed.booking_id,
                    event_type="STALE_APPROVED_FAILED",
                    from_state=BookingState.APPROVED,
                    to_state=BookingState.FAILED,
                    actor="system:stale_recovery",
                    occurred_at_utc=now,
                    payload={"reason": reason},
                ),
            )
            if trip is not None:
                notifier.send_booking_failed(trip, failed, reason)
            failed_count += 1

    return expired_count, failed_count, hold_recovered_count, manual_review_count


def recover_stale_payment_held_bookings(
    *,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    payments: PaymentsPort,
    notifier: NotifierPort,
    clock: ClockPort,
) -> tuple[int, int]:
    """Release stale PAYMENT_HELD bookings (provider call has not happened yet)."""
    now = clock.now_utc()
    cutoff = now - timedelta(seconds=registry.config.stale_booking_threshold_seconds)
    stale = repo.list_stale_in_states({BookingState.PAYMENT_HELD}, cutoff)

    released = 0
    deferred = 0
    for booking in stale:
        ok = _release_payment_held_booking(
            booking,
            repo=repo,
            payments=payments,
            notifier=notifier,
            clock=clock,
            reason="Stale PAYMENT_HELD recovered before provider call; hold released",
        )
        if ok:
            released += 1
        else:
            deferred += 1
    return released, deferred


def mark_stale_bookings_unknown(
    *,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    notifier: NotifierPort,
    clock: ClockPort,
) -> int:
    """Move stale in-flight BOOKING records to UNKNOWN, keeping payment held."""
    now = clock.now_utc()
    cutoff = now - timedelta(seconds=registry.config.stale_booking_threshold_seconds)
    stale = repo.list_stale_bookings(cutoff)
    count = 0
    for booking in stale:
        trip = repo.get_trip(booking.trip_id)
        unknown = booking.transition(
            BookingState.UNKNOWN,
            now_utc=now,
            last_error="Booking exceeded stale threshold without provider outcome",
        )
        repo.save_booking(
            unknown,
            expected_version=booking.version,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=booking.trip_id,
                disruption_id=booking.disruption_id,
                booking_id=booking.booking_id,
                event_type="STALE_BOOKING_MARKED_UNKNOWN",
                from_state=BookingState.BOOKING,
                to_state=BookingState.UNKNOWN,
                actor="system:stale_sweep",
                occurred_at_utc=now,
                payload={
                    "idempotency_key": booking.idempotency_key,
                    "payment_status": booking.payment_status.value,
                },
            ),
        )
        if trip is not None:
            notifier.send_booking_unknown(trip, unknown)
        count += 1
    return count


def recover_stale_in_progress_bookings(
    *,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    payments: PaymentsPort,
    notifier: NotifierPort,
    clock: ClockPort,
) -> StaleRecoverySummary:
    """Run stale recovery across APPROVED, PAYMENT_HELD, and BOOKING."""
    app_exp, app_fail, app_hold, app_rev = recover_stale_approved_bookings(
        repo=repo,
        registry=registry,
        payments=payments,
        notifier=notifier,
        clock=clock,
    )
    ph_rel, ph_def = recover_stale_payment_held_bookings(
        repo=repo,
        registry=registry,
        payments=payments,
        notifier=notifier,
        clock=clock,
    )
    bk_unk = mark_stale_bookings_unknown(
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
    )
    return StaleRecoverySummary(
        approved_expired=app_exp,
        approved_failed=app_fail,
        approved_hold_recovered_and_released=app_hold,
        approved_manual_review=app_rev,
        payment_held_released=ph_rel,
        payment_held_deferred=ph_def,
        bookings_marked_unknown=bk_unk,
    )


def reconcile_unknown_bookings(
    *,
    repo: RepositoryPort,
    registry: ProviderRegistry,
    payments: PaymentsPort,
    notifier: NotifierPort,
    clock: ClockPort,
) -> ReconciliationSummary:
    """Check UNKNOWN bookings by idempotency key up to max_status_checks, then flag manual review.

    Never releases payment or rebooks automatically while status remains unresolved.
    """
    confirmed = 0
    failed = 0
    still_unknown = 0
    flagged = 0

    for booking in repo.list_bookings_in_states({BookingState.UNKNOWN}):
        if booking.manual_review_required:
            continue

        now = clock.now_utc()
        trip = repo.get_trip(booking.trip_id)

        if booking.status_check_attempts >= booking.max_status_checks:
            reviewed = booking.with_update(now_utc=now, manual_review_required=True)
            repo.save_booking(
                reviewed,
                expected_version=booking.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=booking.trip_id,
                    disruption_id=booking.disruption_id,
                    booking_id=booking.booking_id,
                    event_type="MANUAL_REVIEW_FLAGGED",
                    from_state=BookingState.UNKNOWN,
                    to_state=BookingState.UNKNOWN,
                    actor="system:reconcile",
                    occurred_at_utc=now,
                    payload={
                        "attempts": booking.status_check_attempts,
                        "payment_status": booking.payment_status.value,
                    },
                ),
            )
            if trip is not None:
                notifier.send_manual_review_required(trip, reviewed)
            flagged += 1
            continue

        if booking.selected_option is None:
            reviewed = booking.with_update(
                now_utc=now,
                manual_review_required=True,
                last_error="Missing selected option on UNKNOWN booking",
            )
            repo.save_booking(
                reviewed,
                expected_version=booking.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=booking.trip_id,
                    disruption_id=booking.disruption_id,
                    booking_id=booking.booking_id,
                    event_type="MANUAL_REVIEW_FLAGGED",
                    from_state=BookingState.UNKNOWN,
                    to_state=BookingState.UNKNOWN,
                    actor="system:reconcile",
                    occurred_at_utc=now,
                    payload={"reason": reviewed.last_error},
                ),
            )
            if trip is not None:
                notifier.send_manual_review_required(trip, reviewed)
            flagged += 1
            continue

        try:
            provider = registry.assert_provider_matches(booking.selected_option)
            lookup = provider.get_booking_status(
                idempotency_key=booking.idempotency_key,
                provider_booking_ref=booking.provider_booking_ref,
            )
        except Exception as exc:
            lookup = BookingLookupResult(
                status=LookupStatus.STILL_UNKNOWN,
                detail=f"Lookup error: {exc}",
            )

        next_attempts = booking.status_check_attempts + 1

        if lookup.status is LookupStatus.CONFIRMED:
            # Persist payment_capture_ref BEFORE calling payments.capture().
            capture_ref = booking.payment_capture_ref or f"pay_cap_{booking.idempotency_key}"
            capturing = booking.with_update(
                now_utc=now,
                provider_booking_ref=lookup.provider_booking_ref or booking.provider_booking_ref,
                payment_capture_ref=capture_ref,
                status_check_attempts=next_attempts,
            )
            repo.save_booking(
                capturing,
                expected_version=booking.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=capturing.trip_id,
                    disruption_id=capturing.disruption_id,
                    booking_id=capturing.booking_id,
                    event_type="PAYMENT_CAPTURE_INITIATED",
                    from_state=BookingState.UNKNOWN,
                    to_state=BookingState.UNKNOWN,
                    actor="system:reconcile",
                    occurred_at_utc=now,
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
            updated = capturing.transition(
                BookingState.CONFIRMED,
                now_utc=done_now,
                payment_status=(
                    PaymentStatus.CAPTURED if capture_res.success else PaymentStatus.HELD
                ),
            )
            repo.save_booking(
                updated,
                expected_version=capturing.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=booking.trip_id,
                    disruption_id=booking.disruption_id,
                    booking_id=booking.booking_id,
                    event_type="UNKNOWN_RECONCILED_CONFIRMED",
                    from_state=BookingState.UNKNOWN,
                    to_state=BookingState.CONFIRMED,
                    actor="system:reconcile",
                    occurred_at_utc=done_now,
                    payload={
                        "provider_booking_ref": updated.provider_booking_ref,
                        "payment_capture_ref": capture_ref,
                        "attempts": next_attempts,
                        "payment_status": updated.payment_status.value,
                    },
                ),
            )
            if trip is not None:
                notifier.send_booking_confirmed(trip, updated)
            confirmed += 1
            continue

        if lookup.status is LookupStatus.FAILED:
            reason = lookup.detail or "Provider confirmed no booking exists for reference"
            # Persist payment_release_ref BEFORE calling payments.release().
            release_ref = booking.payment_release_ref or f"pay_rel_{booking.idempotency_key}"
            releasing = booking.with_update(
                now_utc=now,
                payment_release_ref=release_ref,
                status_check_attempts=next_attempts,
                last_error=reason,
            )
            repo.save_booking(
                releasing,
                expected_version=booking.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=releasing.trip_id,
                    disruption_id=releasing.disruption_id,
                    booking_id=releasing.booking_id,
                    event_type="PAYMENT_RELEASE_INITIATED",
                    from_state=BookingState.UNKNOWN,
                    to_state=BookingState.UNKNOWN,
                    actor="system:reconcile",
                    occurred_at_utc=now,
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
            updated = releasing.transition(
                BookingState.FAILED,
                now_utc=done_now,
                payment_status=(
                    release_res.status if release_res.success else PaymentStatus.HELD
                ),
                last_error=reason,
            )
            repo.save_booking(
                updated,
                expected_version=releasing.version,
                audit_event=AuditEvent(
                    event_id=f"aud_{uuid4().hex}",
                    trip_id=booking.trip_id,
                    disruption_id=booking.disruption_id,
                    booking_id=booking.booking_id,
                    event_type="UNKNOWN_RECONCILED_FAILED",
                    from_state=BookingState.UNKNOWN,
                    to_state=BookingState.FAILED,
                    actor="system:reconcile",
                    occurred_at_utc=done_now,
                    payload={
                        "reason": reason,
                        "payment_release_ref": release_ref,
                        "attempts": next_attempts,
                        "payment_status": updated.payment_status.value,
                    },
                ),
            )
            if trip is not None:
                notifier.send_booking_failed(trip, updated, reason)
            failed += 1
            continue

        # STILL_UNKNOWN: keep payment HELD, never rebook or release automatically.
        should_flag = next_attempts >= booking.max_status_checks
        updated = booking.with_update(
            now_utc=now,
            status_check_attempts=next_attempts,
            manual_review_required=should_flag,
            last_error=lookup.detail or "Booking status still unresolved",
        )
        repo.save_booking(
            updated,
            expected_version=booking.version,
            audit_event=AuditEvent(
                event_id=f"aud_{uuid4().hex}",
                trip_id=booking.trip_id,
                disruption_id=booking.disruption_id,
                booking_id=booking.booking_id,
                event_type=(
                    "MANUAL_REVIEW_FLAGGED"
                    if should_flag
                    else "UNKNOWN_STATUS_CHECK_UNRESOLVED"
                ),
                from_state=BookingState.UNKNOWN,
                to_state=BookingState.UNKNOWN,
                actor="system:reconcile",
                occurred_at_utc=now,
                payload={
                    "attempts": next_attempts,
                    "max_status_checks": booking.max_status_checks,
                    "manual_review_required": should_flag,
                    "payment_status": updated.payment_status.value,
                    "detail": updated.last_error,
                },
            ),
        )
        still_unknown += 1
        if should_flag:
            flagged += 1
            if trip is not None:
                notifier.send_manual_review_required(trip, updated)

    return ReconciliationSummary(
        confirmed=confirmed,
        failed=failed,
        still_unknown=still_unknown,
        flagged_manual_review=flagged,
    )
