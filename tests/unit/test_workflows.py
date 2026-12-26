"""End-to-end Stage 1 workflow tests using in-memory fake adapters."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.adapters import (
    FakeBusProvider,
    FakeClock,
    FakeFlightProvider,
    FakeNotifier,
    FakePayments,
    FakePreferenceParser,
    InMemoryRepository,
)
from app.domain import (
    ActiveBookingExistsError,
    AppConfig,
    ApprovalChannel,
    AuditEvent,
    Booking,
    BookingState,
    DemoApprovalNotAllowedError,
    DisruptionEvent,
    Option,
    PaymentStatus,
    ProviderConfigError,
    TravelMode,
    Trip,
    UnauthorizedApprovalError,
    UserRules,
    ValidationError,
)
from app.domain.money import FxRates, Money
from app.domain.time_utils import UTC
from app.ports.results import (
    BookingAttemptResult,
    BookingLookupResult,
    BookingOutcome,
    LookupStatus,
    OfferRecheckResult,
)
from app.usecases import (
    ProviderRegistry,
    book_option,
    expire_overdue_approvals,
    handle_cancellation,
    mark_stale_bookings_unknown,
    parse_user_preferences,
    reconcile_unknown_bookings,
    recover_stale_approved_bookings,
    recover_stale_in_progress_bookings,
    recover_stale_payment_held_bookings,
    start_retry_booking,
)

BASE_TIME = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
TRIP_DATE = date(2026, 12, 28)


def _make_trip(
    *,
    trip_id: str = "trip_1",
    is_demo: bool = False,
    session_id: str | None = None,
    linked_tg: str | None = "tg_100",
) -> Trip:
    return Trip(
        trip_id=trip_id,
        flight_number="AI101",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE_TIME + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id=linked_tg,
        is_demo=is_demo,
        session_id=session_id,
    )


def _make_rules(*, max_price: str = "8000", buffer_minutes: int = 30) -> UserRules:
    return UserRules(
        max_price=Money(max_price, "INR"),
        latest_arrival_utc=BASE_TIME + timedelta(hours=10),
        allowed_modes=frozenset({TravelMode.FLIGHT, TravelMode.BUS}),
        buffer_minutes=buffer_minutes,
    )


def _make_option(
    option_id: str,
    *,
    mode: TravelMode = TravelMode.FLIGHT,
    provider: str = "fake",
    dep_min: int = 120,
    arr_min: int = 240,
    price: str = "5000",
    seats: int = 3,
    transfers: int = 0,
    from_dest_min: int = 15,
) -> Option:
    return Option(
        option_id=option_id,
        provider=provider,
        mode=mode,
        carrier="IndiGo" if mode is TravelMode.FLIGHT else "VRL Travels",
        service_code=option_id.upper(),
        origin="DEL",
        destination="BOM",
        departure_utc=BASE_TIME + timedelta(minutes=dep_min),
        arrival_utc=BASE_TIME + timedelta(minutes=arr_min),
        price=Money(price, "INR"),
        seats_available=seats,
        transfers=transfers,
        transfer_from_dest_minutes=from_dest_min,
    )


def _make_env(
    *,
    config: AppConfig | None = None,
    trip: Trip | None = None,
    rules: UserRules | None = None,
    flights: list[Option] | None = None,
    buses: list[Option] | None = None,
    parser: FakePreferenceParser | None = None,
    extra_flight_providers: dict[str, FakeFlightProvider] | None = None,
):
    cfg = config or AppConfig(demo_mode=True, flight_provider="fake", bus_provider="fake")
    t = trip or _make_trip()
    r = rules or _make_rules()
    clock = FakeClock(BASE_TIME)
    repo = InMemoryRepository()
    repo.save_trip(t, r)
    fp = FakeFlightProvider(
        flights
        if flights is not None
        else [
            _make_option("f1", arr_min=240, price="5200"),
            _make_option("f2", arr_min=270, price="4900"),
        ]
    )
    bp = FakeBusProvider(
        buses
        if buses is not None
        else [
            _make_option("b1", mode=TravelMode.BUS, arr_min=420, price="2100", from_dest_min=20),
        ]
    )
    flight_map = {"fake": fp}
    if extra_flight_providers:
        flight_map.update(extra_flight_providers)
    registry = ProviderRegistry(cfg, flight_providers=flight_map, bus_providers={"fake": bp})
    payments = FakePayments()
    notifier = FakeNotifier()
    pref_parser = parser or FakePreferenceParser()
    return {
        "config": cfg,
        "trip": t,
        "rules": r,
        "clock": clock,
        "repo": repo,
        "flights": fp,
        "buses": bp,
        "registry": registry,
        "payments": payments,
        "notifier": notifier,
        "parser": pref_parser,
    }


def _cancel(env, *, event_id: str = "ev_1", status: str = "CANCELLED"):
    event = DisruptionEvent(
        event_id=event_id,
        trip_id=env["trip"].trip_id,
        flight_number=env["trip"].flight_number,
        flight_date=env["trip"].flight_date,
        status=status,
        occurred_at_utc=env["clock"].now_utc(),
    )
    return handle_cancellation(
        event,
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
        preference_parser=env["parser"],
    )


def test_happy_path_persists_booking_before_provider_call() -> None:
    env = _make_env()
    res = _cancel(env)
    assert res.status == "created"
    assert res.booking is not None
    assert res.booking.state is BookingState.SEARCHED
    assert [r.option.option_id for r in res.ranked_options] == ["f1", "f2", "b1"]

    observed_state_during_call: list[tuple[BookingState, str]] = []

    def hook(option: Option, idempotency_key: str) -> None:
        stored = env["repo"].get_booking(res.booking.booking_id)
        assert stored is not None
        observed_state_during_call.append((stored.state, stored.idempotency_key))
        assert idempotency_key == stored.idempotency_key
        assert stored.payment_status is PaymentStatus.HELD

    env["flights"].before_book_hook = hook

    booked = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert booked.status == "confirmed"
    assert booked.booking.state is BookingState.CONFIRMED
    assert booked.booking.payment_status is PaymentStatus.CAPTURED
    assert observed_state_during_call == [(BookingState.BOOKING, res.booking.idempotency_key)]

    timeline = env["repo"].list_timeline(env["trip"].trip_id)
    transitions = [ev.to_state for ev in timeline if ev.from_state != ev.to_state]
    assert transitions == [
        BookingState.DETECTED,
        BookingState.SEARCHED,
        BookingState.APPROVED,
        BookingState.PAYMENT_HELD,
        BookingState.BOOKING,
        BookingState.CONFIRMED,
    ]
    event_types = [ev.event_type for ev in timeline]
    assert "PAYMENT_HOLD_INITIATED" in event_types
    assert "PAYMENT_CAPTURE_INITIATED" in event_types
    assert event_types.index("PAYMENT_HOLD_INITIATED") < event_types.index("PAYMENT_HELD")
    assert event_types.index("PAYMENT_CAPTURE_INITIATED") < event_types.index("BOOKING_CONFIRMED")


def test_duplicate_event_and_duplicate_disruption_dedupe() -> None:
    env = _make_env()
    first = _cancel(env, event_id="ev_1")
    dup_event = _cancel(env, event_id="ev_1")
    dup_natural = _cancel(env, event_id="ev_2_same_flight_date")

    assert first.status == "created"
    assert dup_event.status == "duplicate_event"
    assert dup_natural.status == "duplicate_disruption"
    assert dup_natural.disruption.disruption_id == first.disruption.disruption_id
    assert len(env["repo"].list_bookings_for_trip(env["trip"].trip_id)) == 1
    assert _cancel(env, event_id="ev_delay", status="DELAYED").status == "ignored_non_cancellation"


def test_repository_enforces_one_active_booking_per_disruption() -> None:
    env = _make_env()
    first = _cancel(env)
    now = env["clock"].now_utc()
    second = Booking(
        booking_id="bkg_second",
        disruption_id=first.disruption.disruption_id,
        trip_id=env["trip"].trip_id,
        user_id=env["trip"].user_id,
        state=BookingState.SEARCHED,
        idempotency_key="idem_second",
        created_at_utc=now,
        updated_at_utc=now,
    )
    with pytest.raises(ActiveBookingExistsError):
        env["repo"].save_booking(
            second,
            expected_version=0,
            audit_event=AuditEvent(
                event_id="aud_x",
                trip_id=env["trip"].trip_id,
                disruption_id=first.disruption.disruption_id,
                booking_id="bkg_second",
                event_type="TEST",
                from_state=None,
                to_state=BookingState.SEARCHED,
                actor="test",
                occurred_at_utc=now,
            ),
        )


def test_double_approval_never_creates_two_bookings() -> None:
    env = _make_env()
    res = _cancel(env)
    first = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    second_same = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    second_diff = book_option(
        booking_id=res.booking.booking_id,
        option_id="f2",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )

    assert first.status == "confirmed"
    assert second_same.status == "already_processed"
    assert second_diff.status == "conflict"
    assert len(env["flights"].book_calls) == 1
    assert len(env["payments"].hold_calls) == 1


def test_expired_approval_and_sweep() -> None:
    env = _make_env()
    res = _cancel(env)
    env["clock"].advance(minutes=10)

    attempted = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempted.status == "expired"
    assert attempted.booking.state is BookingState.EXPIRED
    assert env["payments"].hold_calls == []
    assert env["flights"].book_calls == []

    # Also test proactive sweep on a second trip
    trip2 = _make_trip(trip_id="trip_2")
    env["repo"].save_trip(trip2, env["rules"])
    ev2 = DisruptionEvent(
        event_id="ev_sweep",
        trip_id="trip_2",
        flight_number="AI101",
        flight_date=TRIP_DATE,
        status="CANCELLED",
        occurred_at_utc=env["clock"].now_utc(),
    )
    res2 = handle_cancellation(
        ev2,
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    env["clock"].advance(seconds=601)
    swept = expire_overdue_approvals(
        repo=env["repo"], notifier=env["notifier"], clock=env["clock"]
    )
    assert swept == 1
    assert env["repo"].get_booking(res2.booking.booking_id).state is BookingState.EXPIRED


def test_price_rise_reprompts_without_holding_payment() -> None:
    env = _make_env()
    res = _cancel(env)
    orig = env["flights"].offers["f1"]
    raised = replace(orig, price=Money("5800", "INR"))
    env["flights"].recheck_overrides["f1"] = OfferRecheckResult(available=True, option=raised)

    attempt = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempt.status == "price_changed"
    assert attempt.booking.state is BookingState.SEARCHED
    assert env["payments"].hold_calls == []
    assert env["flights"].book_calls == []
    assert env["notifier"].messages[-1].kind == "price_change"
    refreshed_f1 = next(o for o in attempt.booking.available_options if o.option_id == "f1")
    assert refreshed_f1.price == Money("5800", "INR")

    # User re-approves at new price -> books cleanly
    second = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert second.status == "confirmed"
    assert env["payments"].get_amount(second.booking.payment_ref) == Money("5800", "INR")


def test_price_drop_books_at_lower_price() -> None:
    env = _make_env()
    res = _cancel(env)
    orig = env["flights"].offers["f1"]
    dropped = replace(orig, price=Money("4700", "INR"))
    env["flights"].recheck_overrides["f1"] = OfferRecheckResult(available=True, option=dropped)

    booked = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert booked.status == "confirmed"
    assert env["payments"].get_amount(booked.booking.payment_ref) == Money("4700", "INR")


def test_option_unavailable_reprompts_or_no_options() -> None:
    env = _make_env(flights=[_make_option("only_opt")], buses=[])
    res = _cancel(env)
    env["flights"].recheck_overrides["only_opt"] = OfferRecheckResult(
        available=False, reason="Sold out"
    )
    attempt = book_option(
        booking_id=res.booking.booking_id,
        option_id="only_opt",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempt.status == "option_unavailable"
    assert attempt.booking.state is BookingState.NO_OPTIONS
    assert env["payments"].hold_calls == []
    assert env["flights"].book_calls == []
    assert env["notifier"].messages[-1].kind == "no_options"

    # With alternatives remaining, reprompts in SEARCHED excluding the gone option
    env2 = _make_env(
        flights=[_make_option("gone", arr_min=200), _make_option("backup", arr_min=260)],
        buses=[],
    )
    res2 = _cancel(env2)
    env2["flights"].recheck_overrides["gone"] = OfferRecheckResult(
        available=False, reason="Sold out"
    )
    attempt2 = book_option(
        booking_id=res2.booking.booking_id,
        option_id="gone",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env2["repo"],
        registry=env2["registry"],
        payments=env2["payments"],
        notifier=env2["notifier"],
        clock=env2["clock"],
    )
    assert attempt2.status == "option_unavailable"
    assert attempt2.booking.state is BookingState.SEARCHED
    assert [o.option_id for o in attempt2.booking.available_options] == ["backup"]
    assert env2["notifier"].messages[-1].kind == "option_unavailable"
    assert env2["payments"].hold_calls == []


def test_price_rise_over_budget_becomes_no_options() -> None:
    env = _make_env(flights=[_make_option("only_f1", price="7500")], buses=[])
    res = _cancel(env)
    raised = replace(env["flights"].offers["only_f1"], price=Money("9500", "INR"))
    env["flights"].recheck_overrides["only_f1"] = OfferRecheckResult(
        available=True, option=raised
    )
    attempt = book_option(
        booking_id=res.booking.booking_id,
        option_id="only_f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempt.status == "price_changed"
    assert attempt.booking.state is BookingState.NO_OPTIONS
    assert env["payments"].hold_calls == []
    assert env["notifier"].messages[-1].kind == "no_options"


def test_no_matching_options_books_nothing() -> None:
    env = _make_env(rules=_make_rules(max_price="1000"))
    res = _cancel(env)
    assert res.booking.state is BookingState.NO_OPTIONS
    assert res.ranked_options == ()
    assert env["notifier"].messages[-1].kind == "no_options"
    assert env["flights"].book_calls == []


def test_booking_failure_releases_payment() -> None:
    env = _make_env()
    res = _cancel(env)
    env["flights"].book_behavior["f1"] = BookingAttemptResult(
        outcome=BookingOutcome.FAILED,
        error_message="Airline rejected PNR",
    )
    attempt = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempt.status == "failed"
    assert attempt.booking.state is BookingState.FAILED
    assert attempt.booking.payment_status is PaymentStatus.RELEASED
    assert env["payments"].get_status(attempt.booking.payment_ref) is PaymentStatus.RELEASED


def test_timeout_keeps_payment_held_and_reconciles_with_limit() -> None:
    env = _make_env(config=AppConfig(max_status_checks=2))
    res = _cancel(env)
    env["flights"].book_behavior["f1"] = TimeoutError("socket timed out")
    env["flights"].lookup_scripts[res.booking.idempotency_key] = [
        BookingLookupResult(status=LookupStatus.STILL_UNKNOWN, detail="Pending supplier"),
        BookingLookupResult(status=LookupStatus.STILL_UNKNOWN, detail="Still pending"),
    ]

    attempt = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempt.status == "unknown"
    assert attempt.booking.state is BookingState.UNKNOWN
    assert attempt.booking.payment_status is PaymentStatus.HELD

    s1 = reconcile_unknown_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    b1 = env["repo"].get_booking(res.booking.booking_id)
    assert s1.still_unknown == 1 and s1.flagged_manual_review == 0
    assert b1.status_check_attempts == 1
    assert b1.manual_review_required is False
    assert b1.payment_status is PaymentStatus.HELD

    s2 = reconcile_unknown_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    b2 = env["repo"].get_booking(res.booking.booking_id)
    assert s2.flagged_manual_review == 1
    assert b2.state is BookingState.UNKNOWN
    assert b2.status_check_attempts == 2
    assert b2.manual_review_required is True
    assert b2.payment_status is PaymentStatus.HELD

    # Further runs skip manual-review bookings (bounded checks, no release, no rebook)
    s3 = reconcile_unknown_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert s3.still_unknown == 0 and s3.flagged_manual_review == 0
    assert len(env["flights"].lookup_calls) == 2
    assert len(env["flights"].book_calls) == 1
    assert env["payments"].release_calls == []


def test_stale_booking_moved_to_unknown_then_reconciled() -> None:
    env = _make_env(config=AppConfig(stale_booking_threshold_seconds=60))
    res = _cancel(env)
    now = env["clock"].now_utc()
    opt = res.booking.available_options[0]

    pay_res = env["payments"].hold(
        idempotency_key=res.booking.idempotency_key, amount=opt.price, user_id="user_1"
    )
    approved = res.booking.transition(
        BookingState.APPROVED,
        now_utc=now,
        selected_option=opt,
        provider_name="fake",
        quoted_price=opt.price,
    )
    held = approved.transition(
        BookingState.PAYMENT_HELD,
        now_utc=now,
        payment_status=PaymentStatus.HELD,
        payment_ref=pay_res.payment_ref,
    )
    stuck = held.transition(
        BookingState.BOOKING,
        now_utc=now,
        booking_started_at_utc=now,
    )
    env["repo"].save_booking(stuck, expected_version=res.booking.version)

    # Provider actually created the booking before process crashed
    env["flights"].bookings_by_idempotency_key[res.booking.idempotency_key] = "FLT-RECOVERED"

    env["clock"].advance(seconds=61)
    moved = mark_stale_bookings_unknown(
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert moved == 1
    after_stale = env["repo"].get_booking(res.booking.booking_id)
    assert after_stale.state is BookingState.UNKNOWN
    assert after_stale.payment_status is PaymentStatus.HELD

    summary = reconcile_unknown_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert summary.confirmed == 1
    reconciled = env["repo"].get_booking(res.booking.booking_id)
    assert reconciled.state is BookingState.CONFIRMED
    assert reconciled.provider_booking_ref == "FLT-RECOVERED"
    assert reconciled.payment_status is PaymentStatus.CAPTURED
    assert env["flights"].lookup_calls == [(res.booking.idempotency_key, None)]


def test_unknown_reconciled_failed_releases_payment() -> None:
    env = _make_env()
    res = _cancel(env)
    env["flights"].book_behavior["f1"] = TimeoutError("drop")
    env["flights"].lookup_scripts[res.booking.idempotency_key] = [
        BookingLookupResult(status=LookupStatus.FAILED, detail="Definitively not created")
    ]
    book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    summary = reconcile_unknown_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    final = env["repo"].get_booking(res.booking.booking_id)
    assert summary.failed == 1
    assert final.state is BookingState.FAILED
    assert final.payment_status is PaymentStatus.RELEASED


def test_no_provider_fallback_during_booking() -> None:
    other = FakeFlightProvider(provider_name="other_provider")
    env = _make_env(extra_flight_providers={"other_provider": other})
    res = _cancel(env)

    # Swap config to a provider that differs from option.provider ("fake")
    alt_registry = ProviderRegistry(
        AppConfig(flight_provider="other_provider", bus_provider="fake"),
        flight_providers={"fake": env["flights"], "other_provider": other},
        bus_providers={"fake": env["buses"]},
    )
    with pytest.raises(ProviderConfigError):
        book_option(
            booking_id=res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=alt_registry,
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
    assert other.book_calls == []
    assert env["flights"].book_calls == []
    assert env["payments"].hold_calls == []

    # Also test unregistered configured provider
    missing_registry = ProviderRegistry(
        AppConfig(flight_provider="duffel_test", bus_provider="fake"),
        flight_providers={"fake": env["flights"]},
        bus_providers={"fake": env["buses"]},
    )
    with pytest.raises(ProviderConfigError):
        book_option(
            booking_id=res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=missing_registry,
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )


def test_telegram_and_demo_web_authorization_rules() -> None:
    # Unlinked/wrong Telegram user blocked
    env = _make_env()
    res = _cancel(env)
    with pytest.raises(UnauthorizedApprovalError):
        book_option(
            booking_id=res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_attacker",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )

    # Demo web allowed only in demo_mode + demo trip + matching session + fake providers
    demo_trip = _make_trip(trip_id="demo_1", is_demo=True, session_id="sess_abc", linked_tg=None)
    demo_env = _make_env(trip=demo_trip)
    demo_res = _cancel(demo_env)

    # Wrong session rejected
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=demo_res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_other",
            repo=demo_env["repo"],
            registry=demo_env["registry"],
            payments=demo_env["payments"],
            notifier=demo_env["notifier"],
            clock=demo_env["clock"],
        )

    # demo_mode=False rejected
    prod_cfg_registry = ProviderRegistry(
        AppConfig(demo_mode=False, flight_provider="fake", bus_provider="fake"),
        flight_providers={"fake": demo_env["flights"]},
        bus_providers={"fake": demo_env["buses"]},
    )
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=demo_res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_abc",
            repo=demo_env["repo"],
            registry=prod_cfg_registry,
            payments=demo_env["payments"],
            notifier=demo_env["notifier"],
            clock=demo_env["clock"],
        )

    # Non-fake provider rejected even in demo mode
    duffel_mock = FakeFlightProvider(provider_name="duffel_test")
    non_fake_registry = ProviderRegistry(
        AppConfig(demo_mode=True, flight_provider="duffel_test", bus_provider="fake"),
        flight_providers={"duffel_test": duffel_mock, "fake": demo_env["flights"]},
        bus_providers={"fake": demo_env["buses"]},
    )
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=demo_res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_abc",
            repo=demo_env["repo"],
            registry=non_fake_registry,
            payments=demo_env["payments"],
            notifier=demo_env["notifier"],
            clock=demo_env["clock"],
        )

    # Matching session + demo_mode + demo trip + fake providers succeeds
    ok = book_option(
        booking_id=demo_res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.DEMO_WEB,
        actor_id="visitor",
        session_id="sess_abc",
        repo=demo_env["repo"],
        registry=demo_env["registry"],
        payments=demo_env["payments"],
        notifier=demo_env["notifier"],
        clock=demo_env["clock"],
    )
    assert ok.status == "confirmed"


def test_llm_unavailable_falls_back_cleanly() -> None:
    broken_parser = FakePreferenceParser(fail_with=RuntimeError("Groq unavailable"))
    env = _make_env(parser=broken_parser)
    res = _cancel(env)
    assert res.booking.state is BookingState.SEARCHED
    assert "Top replacement options" in (res.booking.explanation or "")
    assert "IST" in (res.booking.explanation or "")

    patch = parse_user_preferences(
        "Max ₹6,500, no buses, buffer 45 min, arrive by 18:30 IST",
        env["rules"],
        TRIP_DATE,
        parser=broken_parser,
    )
    assert patch.source == "fallback"
    updated = patch.apply_to(env["rules"])
    assert updated.max_price == Money("6500.00", "INR")
    assert updated.allowed_modes == frozenset({TravelMode.FLIGHT})
    assert updated.buffer_minutes == 45
    assert updated.latest_arrival_utc == datetime(2026, 12, 28, 13, 0, tzinfo=UTC)
    assert broken_parser.explain_calls == 1
    assert broken_parser.parse_calls == 1
    assert FxRates({("USD", "INR"): Decimal("84")}).convert(Money("1", "USD"), "INR") == Money(
        "84", "INR"
    )


def test_payment_refs_saved_before_calls_and_idempotent() -> None:
    env = _make_env()
    res = _cancel(env)
    seen: dict[str, str | None] = {}

    env["payments"].before_hold_hook = lambda key: seen.__setitem__(
        "hold", env["repo"].get_booking(res.booking.booking_id).payment_hold_ref
    ) or seen.__setitem__("hold_arg", key)
    env["payments"].before_capture_hook = lambda ref, key: seen.__setitem__(
        "capture", env["repo"].get_booking(res.booking.booking_id).payment_capture_ref
    ) or seen.__setitem__("capture_arg", key)

    booked = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert booked.status == "confirmed"
    assert seen["hold"] is not None and seen["hold"] == seen["hold_arg"]
    assert seen["capture"] is not None and seen["capture"] == seen["capture_arg"]

    # Repeating hold and capture with the same pre-saved refs is strictly idempotent
    r_hold = env["payments"].hold(
        idempotency_key=booked.booking.payment_hold_ref,
        amount=Money("5200", "INR"),
        user_id="user_1",
    )
    r_cap = env["payments"].capture(
        payment_ref=booked.booking.payment_ref,
        idempotency_key=booked.booking.payment_capture_ref,
    )
    assert r_hold.payment_ref == booked.booking.payment_ref
    assert r_cap.status is PaymentStatus.CAPTURED

    # Also verify payment_release_ref is saved before calling release() on failure
    env2 = _make_env()
    res2 = _cancel(env2)
    env2["flights"].book_behavior["f1"] = BookingAttemptResult(
        outcome=BookingOutcome.FAILED, error_message="Sold out at ticketing"
    )
    rel_seen: dict[str, str | None] = {}
    env2["payments"].before_release_hook = lambda ref, key: rel_seen.__setitem__(
        "release", env2["repo"].get_booking(res2.booking.booking_id).payment_release_ref
    ) or rel_seen.__setitem__("release_arg", key)
    failed = book_option(
        booking_id=res2.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env2["repo"],
        registry=env2["registry"],
        payments=env2["payments"],
        notifier=env2["notifier"],
        clock=env2["clock"],
    )
    assert failed.status == "failed"
    assert rel_seen["release"] is not None and rel_seen["release"] == rel_seen["release_arg"]
    r_rel = env2["payments"].release(
        payment_ref=failed.booking.payment_ref,
        idempotency_key=failed.booking.payment_release_ref,
        reason="duplicate release retry",
    )
    assert r_rel.status is PaymentStatus.RELEASED


def test_stale_approved_recovers_lost_hold_and_releases_safely() -> None:
    env = _make_env(config=AppConfig(stale_booking_threshold_seconds=60))
    res = _cancel(env)
    env["payments"].simulate_lost_hold_response = True

    attempt = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert attempt.status == "pending_recovery"
    assert attempt.booking.state is BookingState.APPROVED
    assert attempt.booking.payment_hold_ref is not None
    assert env["flights"].book_calls == []

    # expire_overdue_approvals must NOT discard APPROVED with payment_hold_ref saved
    env["clock"].advance(minutes=11)
    assert expire_overdue_approvals(
        repo=env["repo"], notifier=env["notifier"], clock=env["clock"]
    ) == 0

    app_exp, app_fail, app_hold, app_rev = recover_stale_approved_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert (app_exp, app_fail, app_hold, app_rev) == (0, 0, 1, 0)
    recovered = env["repo"].get_booking(res.booking.booking_id)
    assert recovered.state is BookingState.FAILED
    assert recovered.payment_status is PaymentStatus.RELEASED
    assert recovered.payment_release_ref is not None
    assert env["payments"].get_status(recovered.payment_ref) is PaymentStatus.RELEASED
    assert env["flights"].book_calls == []


def test_stale_approved_without_hold_expires_or_fails() -> None:
    # Non-expired stale APPROVED with no hold -> FAILED
    env = _make_env(config=AppConfig(stale_booking_threshold_seconds=60))
    res = _cancel(env)
    now = env["clock"].now_utc()
    opt = res.booking.available_options[0]
    stuck = res.booking.transition(
        BookingState.APPROVED,
        now_utc=now,
        selected_option=opt,
        provider_name="fake",
        quoted_price=opt.price,
    )
    env["repo"].save_booking(stuck, expected_version=res.booking.version)
    env["clock"].advance(seconds=61)
    summary = recover_stale_in_progress_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert summary.approved_failed == 1
    assert env["repo"].get_booking(res.booking.booking_id).state is BookingState.FAILED

    # Expired stale APPROVED with no hold -> EXPIRED
    env2 = _make_env(config=AppConfig(stale_booking_threshold_seconds=60))
    res2 = _cancel(env2)
    now2 = env2["clock"].now_utc()
    opt2 = res2.booking.available_options[0]
    stuck2 = res2.booking.transition(
        BookingState.APPROVED,
        now_utc=now2,
        selected_option=opt2,
        provider_name="fake",
        quoted_price=opt2.price,
    )
    env2["repo"].save_booking(stuck2, expected_version=res2.booking.version)
    env2["clock"].advance(minutes=11)
    summary2 = recover_stale_in_progress_bookings(
        repo=env2["repo"],
        registry=env2["registry"],
        payments=env2["payments"],
        notifier=env2["notifier"],
        clock=env2["clock"],
    )
    assert summary2.approved_expired == 1
    assert env2["repo"].get_booking(res2.booking.booking_id).state is BookingState.EXPIRED


def test_stale_payment_held_retries_release_idempotently() -> None:
    env = _make_env(config=AppConfig(stale_booking_threshold_seconds=60))
    res = _cancel(env)
    now = env["clock"].now_utc()
    opt = res.booking.available_options[0]
    hold_ref = f"pay_hold_{res.booking.idempotency_key}"
    pay = env["payments"].hold(idempotency_key=hold_ref, amount=opt.price, user_id="user_1")
    approved = res.booking.transition(
        BookingState.APPROVED,
        now_utc=now,
        selected_option=opt,
        provider_name="fake",
        quoted_price=opt.price,
        payment_hold_ref=hold_ref,
    )
    held = approved.transition(
        BookingState.PAYMENT_HELD,
        now_utc=now,
        payment_status=PaymentStatus.HELD,
        payment_ref=pay.payment_ref,
    )
    env["repo"].save_booking(held, expected_version=res.booking.version)

    env["clock"].advance(seconds=61)
    env["payments"].fail_next_release = True
    rel1, def1 = recover_stale_payment_held_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert (rel1, def1) == (0, 1)
    mid = env["repo"].get_booking(res.booking.booking_id)
    assert mid.state is BookingState.PAYMENT_HELD
    assert mid.payment_release_ref is not None
    assert env["payments"].get_status(pay.payment_ref) is PaymentStatus.HELD

    # Next sweep after backoff reuses the exact same saved payment_release_ref
    env["clock"].advance(seconds=61)
    rel2, def2 = recover_stale_payment_held_bookings(
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert (rel2, def2) == (1, 0)
    final = env["repo"].get_booking(res.booking.booking_id)
    assert final.state is BookingState.FAILED
    assert final.payment_status is PaymentStatus.RELEASED
    assert env["payments"].release_calls == [
        (pay.payment_ref, mid.payment_release_ref),
        (pay.payment_ref, mid.payment_release_ref),
    ]


def test_retry_booking_after_failed_and_expired_preserves_history() -> None:
    # Retry after FAILED succeeds and preserves attempt #1
    env = _make_env()
    res = _cancel(env)
    env["flights"].book_behavior["f1"] = BookingAttemptResult(
        outcome=BookingOutcome.FAILED, error_message="Temporary reject"
    )
    first = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert first.booking.state is BookingState.FAILED

    # Wrong Telegram user cannot request retry
    with pytest.raises(UnauthorizedApprovalError):
        start_retry_booking(
            disruption_id=res.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_other",
            repo=env["repo"],
            registry=env["registry"],
            notifier=env["notifier"],
            clock=env["clock"],
        )

    retry = start_retry_booking(
        disruption_id=res.disruption.disruption_id,
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert retry.booking.attempt_number == 2
    assert retry.booking.previous_booking_id == first.booking.booking_id
    assert retry.booking.idempotency_key != first.booking.idempotency_key
    assert retry.booking.state is BookingState.SEARCHED

    # Cannot start a 3rd attempt while attempt #2 is active (SEARCHED)
    with pytest.raises(ActiveBookingExistsError):
        start_retry_booking(
            disruption_id=res.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            notifier=env["notifier"],
            clock=env["clock"],
        )

    # Confirm attempt #2 -> cannot retry while CONFIRMED either
    env["flights"].book_behavior.pop("f1", None)
    second = book_option(
        booking_id=retry.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env["repo"],
        registry=env["registry"],
        payments=env["payments"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    assert second.booking.state is BookingState.CONFIRMED
    with pytest.raises(ActiveBookingExistsError):
        start_retry_booking(
            disruption_id=res.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            notifier=env["notifier"],
            clock=env["clock"],
        )

    history = env["repo"].list_bookings_for_disruption(res.disruption.disruption_id)
    assert [(b.attempt_number, b.state) for b in history] == [
        (1, BookingState.FAILED),
        (2, BookingState.CONFIRMED),
    ]

    # Retry after EXPIRED succeeds; retry blocked during UNKNOWN and after NO_OPTIONS
    env_exp = _make_env()
    res_exp = _cancel(env_exp)
    env_exp["clock"].advance(minutes=11)
    assert expire_overdue_approvals(
        repo=env_exp["repo"], notifier=env_exp["notifier"], clock=env_exp["clock"]
    ) == 1
    retry_exp = start_retry_booking(
        disruption_id=res_exp.disruption.disruption_id,
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env_exp["repo"],
        registry=env_exp["registry"],
        notifier=env_exp["notifier"],
        clock=env_exp["clock"],
    )
    assert retry_exp.booking.attempt_number == 2
    assert retry_exp.booking.state is BookingState.SEARCHED

    # Push retry_exp into UNKNOWN -> retry must be refused
    env_exp["flights"].book_behavior["f1"] = TimeoutError("stuck")
    unk = book_option(
        booking_id=retry_exp.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=env_exp["repo"],
        registry=env_exp["registry"],
        payments=env_exp["payments"],
        notifier=env_exp["notifier"],
        clock=env_exp["clock"],
    )
    assert unk.booking.state is BookingState.UNKNOWN
    with pytest.raises(ActiveBookingExistsError):
        start_retry_booking(
            disruption_id=res_exp.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env_exp["repo"],
            registry=env_exp["registry"],
            notifier=env_exp["notifier"],
            clock=env_exp["clock"],
        )

    # NO_OPTIONS is not retryable via start_retry_booking
    env_none = _make_env(rules=_make_rules(max_price="1000"))
    res_none = _cancel(env_none)
    with pytest.raises(ValidationError):
        start_retry_booking(
            disruption_id=res_none.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env_none["repo"],
            registry=env_none["registry"],
            notifier=env_none["notifier"],
            clock=env_none["clock"],
        )
