"""Unit tests for Stage 2 API, security, rate limit, settlement sweep, leases, and retry gate."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.adapters import (
    FakeBusProvider,
    FakeClock,
    FakeFlightProvider,
    FakeNotifier,
    FakePayments,
    InMemoryRepository,
)
from app.adapters.groq_parser import LangGraphGroqPreferenceParser
from app.api.dependencies import AppContainer
from app.api.main import create_app
from app.api.rate_limit import RateLimiter
from app.api.security import compute_hmac_signature
from app.domain import (
    AppConfig,
    ApprovalChannel,
    BookingState,
    DisruptionEvent,
    Option,
    PaymentNotSettledError,
    PaymentStatus,
    TravelMode,
    Trip,
    UserRules,
)
from app.domain.money import Money
from app.ports.results import BookingAttemptResult, BookingOutcome
from app.settings import Settings
from app.usecases import (
    ProviderRegistry,
    book_option,
    handle_cancellation,
    recover_stale_approved_bookings,
    retry_pending_payment_settlements,
    start_retry_booking,
)

BASE = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
TRIP_DATE = date(2026, 12, 28)


def _container(*, demo_mode: bool = True, rpm: int = 60) -> AppContainer:
    cfg = Settings(demo_mode=demo_mode, webhook_hmac_secret="test-secret-123")
    clock = FakeClock(BASE)
    repo = InMemoryRepository()
    opt = Option(
        option_id="f1",
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="IndiGo",
        service_code="6E-101",
        origin="DEL",
        destination="BOM",
        departure_utc=BASE + timedelta(hours=2),
        arrival_utc=BASE + timedelta(hours=4),
        price=Money("5000", "INR"),
        seats_available=2,
    )
    registry = ProviderRegistry(
        cfg.to_domain_config(),
        flight_providers={"fake": FakeFlightProvider([opt])},
        bus_providers={"fake": FakeBusProvider()},
    )
    return AppContainer(
        settings=cfg,
        repo=repo,
        payments=FakePayments(),
        notifier=FakeNotifier(),
        clock=clock,
        registry=registry,
        preference_parser=None,
        rate_limiter=RateLimiter(requests_per_minute=rpm),
    )


def _trip_payload(*, is_demo: bool = False) -> dict:
    return {
        "flight_number": "AI101",
        "flight_date": TRIP_DATE.isoformat(),
        "origin": "DEL",
        "destination": "BOM",
        "scheduled_arrival_utc": (BASE + timedelta(hours=3)).isoformat(),
        "user_id": "user_1",
        "is_demo": is_demo,
        "rules": {
            "max_price_amount": "8000.00",
            "max_price_currency": "INR",
            "latest_arrival_utc": (BASE + timedelta(hours=10)).isoformat(),
            "allowed_modes": ["FLIGHT", "BUS"],
            "buffer_minutes": 30,
        },
    }


def test_api_trips_webhook_hmac_dedupe_and_timeline() -> None:
    c = _container()
    client = TestClient(create_app(c))

    created = client.post("/trips", json=_trip_payload())
    assert created.status_code == 201
    trip_id = created.json()["trip_id"]
    assert created.json()["scheduled_arrival_ist"].endswith("IST")

    raw = json.dumps(
        {
            "event_id": "ev_wh_1",
            "trip_id": trip_id,
            "flight_number": "AI101",
            "flight_date": TRIP_DATE.isoformat(),
            "status": "CANCELLED",
            "occurred_at_utc": BASE.isoformat(),
            "reason": "Weather",
        }
    ).encode()

    # Missing/bad signature rejected
    assert client.post("/webhooks/flight-status", content=raw).status_code == 401
    assert (
        client.post(
            "/webhooks/flight-status",
            content=raw,
            headers={"X-Webhook-Signature": "sha256=bad"},
        ).status_code
        == 401
    )

    sig = compute_hmac_signature(raw, c.settings.webhook_hmac_secret)
    ok = client.post(
        "/webhooks/flight-status",
        content=raw,
        headers={"X-Webhook-Signature": sig},
    )
    assert ok.status_code == 202
    assert ok.json()["status"] == "created"
    assert ok.json()["booking_state"] == "DETECTED"
    assert len(c.repo.outbox_events) == 1

    # Duplicate event id
    dup = client.post(
        "/webhooks/flight-status",
        content=raw,
        headers={"X-Webhook-Signature": sig},
    )
    assert dup.status_code == 202
    assert dup.json()["status"] == "duplicate_event"
    assert len(c.repo.outbox_events) == 1

    tl = client.get(f"/trips/{trip_id}/timeline")
    assert tl.status_code == 200
    assert len(tl.json()["events"]) == 1
    assert tl.json()["events"][0]["event_type"] == "DISRUPTION_DETECTED"
    assert tl.json()["events"][0]["occurred_at_ist"].endswith("IST")


def test_demo_web_session_isolation_approval_retry_and_hidden_fields() -> None:
    c = _container(demo_mode=True)
    app = create_app(c)
    alice = TestClient(app)
    bob = TestClient(app)

    created = alice.post("/trips", json=_trip_payload(is_demo=True))
    assert created.status_code == 201
    trip_id = created.json()["trip_id"]

    # Bob sees zero trips and cannot access or approve Alice's trip
    assert bob.get("/demo/trips").json()["trips"] == []
    assert bob.get(f"/trips/{trip_id}").status_code == 403
    assert len(alice.get("/demo/trips").json()["trips"]) == 1

    # Cancel and simulate worker searching options
    cancel = alice.post(f"/demo/trips/{trip_id}/cancel", json={"reason": "Weather"})
    assert cancel.status_code == 202
    booking_id = cancel.json()["booking_id"]
    disruption_id = cancel.json()["disruption_id"]
    from app.usecases.search_options import search_options

    search_options(
        booking=c.repo.get_booking(booking_id),
        trip=c.repo.get_trip(trip_id),
        rules=c.repo.get_user_rules(trip_id),
        repo=c.repo,
        registry=c.registry,
        notifier=c.notifier,
        clock=c.clock,
    )

    # Check internal fields are hidden from public GET /trips/{id}, /demo/trips, /timeline
    forbidden_keys = {
        "idempotency_key",
        "version",
        "lease_owner",
        "lease_expires_at_utc",
        "payment_hold_ref",
        "payment_capture_ref",
        "payment_release_ref",
        "payment_refund_ref",
        "source_event_id",
        "session_id",
        "linked_telegram_user_id",
        "last_error",
        "user_id",
        "passenger_name",
    }
    trip_json = alice.get(f"/trips/{trip_id}").json()
    assert not (forbidden_keys & set(trip_json.keys()))
    bk_json = trip_json["bookings"][0]
    assert not (forbidden_keys & set(bk_json.keys()))
    assert bk_json["available_options"][0]["door_to_door_arrival_ist"].endswith("IST")

    tl_json = alice.get(f"/trips/{trip_id}/timeline").json()
    for ev in tl_json["events"]:
        assert not (forbidden_keys & set(ev["details"].keys()))

    # Bob cannot approve Alice's booking
    assert (
        bob.post(
            f"/demo/trips/{trip_id}/bookings/{booking_id}/approve",
            json={"option_id": "f1"},
        ).status_code
        == 403
    )

    # Alice approves and confirms booking; repeat tap is idempotent
    ok = alice.post(
        f"/demo/trips/{trip_id}/bookings/{booking_id}/approve",
        json={"option_id": "f1"},
    )
    assert ok.status_code == 200
    assert ok.json()["booking_state"] == "CONFIRMED"
    assert ok.json()["payment_status"] == "CAPTURED"
    assert ok.json()["provider_booking_ref"]

    # Retry blocked while CONFIRMED
    assert (
        alice.post(f"/demo/trips/{trip_id}/disruptions/{disruption_id}/retry").status_code
        == 409
    )


def test_fail_fast_settings_validation() -> None:
    from app.domain.errors import ProviderConfigError, ValidationError

    with pytest.raises(ProviderConfigError, match="duffel_test_"):
        Settings(flight_provider="duffel_test").validate_fail_fast()
    with pytest.raises(ProviderConfigError, match="Unsupported FLIGHT_PROVIDER"):
        Settings(flight_provider="bogus_airline").validate_fail_fast()
    with pytest.raises(ProviderConfigError, match="BUS_PROVIDER"):
        Settings(bus_provider="real_bus").validate_fail_fast()
    with pytest.raises(ProviderConfigError, match="AEROAPI_API_KEY"):
        Settings(flight_status_provider="aeroapi", aeroapi_api_key="").validate_fail_fast()
    with pytest.raises(ValidationError, match="CORS_ORIGINS"):
        Settings(cors_origins="*").validate_fail_fast()
    with pytest.raises(ValidationError, match="WEBHOOK_HMAC_SECRET"):
        Settings(app_env="production").validate_fail_fast()
    with pytest.raises(ValidationError, match="MOCK_AIRLINE_ADMIN_ENABLED"):
        Settings(
            app_env="production",
            webhook_hmac_secret="a" * 24,
            session_secret="b" * 24,
            mock_airline_admin_enabled=True,
        ).validate_fail_fast()


def test_api_demo_session_isolation_and_demo_mode_gate() -> None:
    c = _container(demo_mode=True)
    client = TestClient(create_app(c))
    created = client.post("/trips", json=_trip_payload(is_demo=True))
    assert created.status_code == 201
    trip_id = created.json()["trip_id"]

    other = TestClient(create_app(c))
    assert other.get(f"/trips/{trip_id}").status_code == 403
    assert other.post(f"/demo/trips/{trip_id}/cancel", json={}).status_code == 403

    cancel = client.post(f"/demo/trips/{trip_id}/cancel", json={"reason": "Demo"})
    assert cancel.status_code == 202
    assert cancel.json()["status"] == "created"

    # Disabled when demo_mode=False
    prod_client = TestClient(create_app(_container(demo_mode=False)))
    assert prod_client.post("/trips", json=_trip_payload(is_demo=True)).status_code == 403


def test_api_rate_limit_and_validation() -> None:
    c = _container(rpm=2)
    client = TestClient(create_app(c))
    assert client.post("/trips", json=_trip_payload()).status_code == 201
    assert client.post("/trips", json=_trip_payload()).status_code == 201
    assert client.post("/trips", json=_trip_payload()).status_code == 429

    # Naive datetime rejected with 422
    bad = _trip_payload()
    bad["scheduled_arrival_utc"] = "2026-12-28T09:00:00"
    assert TestClient(create_app(_container())).post("/trips", json=bad).status_code == 422


def test_groq_parser_falls_back_without_api_key() -> None:
    parser = LangGraphGroqPreferenceParser(api_key="")
    rules = UserRules(
        max_price=Money("8000", "INR"),
        latest_arrival_utc=BASE + timedelta(hours=8),
    )
    patch = parser.parse_preferences("max ₹5,000 flights only", rules, TRIP_DATE)
    assert patch.source == "fallback"
    assert patch.max_price == Money("5000.00", "INR")
    assert patch.allowed_modes == frozenset({TravelMode.FLIGHT})


def test_pending_settlement_sweep_and_retry_payment_gate() -> None:
    clock = FakeClock(BASE)
    repo = InMemoryRepository()
    trip = Trip(
        trip_id="t1",
        flight_number="AI101",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="tg_1",
    )
    rules = UserRules(max_price=Money("8000", "INR"), latest_arrival_utc=BASE + timedelta(hours=9))
    repo.save_trip(trip, rules)
    opt = Option(
        option_id="f1",
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="IndiGo",
        service_code="6E-1",
        origin="DEL",
        destination="BOM",
        departure_utc=BASE + timedelta(hours=2),
        arrival_utc=BASE + timedelta(hours=4),
        price=Money("5000", "INR"),
        seats_available=2,
    )
    fp = FakeFlightProvider([opt])
    registry = ProviderRegistry(
        AppConfig(max_payment_settlement_attempts=2),
        flight_providers={"fake": fp},
        bus_providers={"fake": FakeBusProvider()},
    )
    payments = FakePayments()
    notifier = FakeNotifier()

    res = handle_cancellation(
        DisruptionEvent(
            event_id="ev1",
            trip_id="t1",
            flight_number="AI101",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=BASE,
        ),
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
    )

    # Fail booking AND fail release transiently -> FAILED with payment still HELD!
    fp.book_behavior["f1"] = BookingAttemptResult(
        outcome=BookingOutcome.FAILED, error_message="Rejected"
    )
    payments.fail_next_release = True
    failed = book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_1",
        repo=repo,
        registry=registry,
        payments=payments,
        notifier=notifier,
        clock=clock,
    )
    assert failed.booking.state is BookingState.FAILED
    assert failed.booking.payment_status is PaymentStatus.HELD

    # Retry MUST be blocked while previous attempt's payment is HELD
    with pytest.raises(PaymentNotSettledError):
        start_retry_booking(
            disruption_id=res.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_1",
            repo=repo,
            registry=registry,
            notifier=notifier,
            clock=clock,
        )

    # Sweep releases pending FAILED hold
    s1 = retry_pending_payment_settlements(
        repo=repo,
        registry=registry,
        payments=payments,
        notifier=notifier,
        clock=clock,
    )
    assert s1.released == 1
    assert repo.get_booking(res.booking.booking_id).payment_status is PaymentStatus.RELEASED

    # Now retry succeeds!
    retry = start_retry_booking(
        disruption_id=res.disruption.disruption_id,
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_1",
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
    )
    assert retry.booking.attempt_number == 2

    # Also test capture retry hitting limit -> manual_review_required=True
    fp.book_behavior.pop("f1", None)
    payments.fail_next_capture = True
    conf = book_option(
        booking_id=retry.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_1",
        repo=repo,
        registry=registry,
        payments=payments,
        notifier=notifier,
        clock=clock,
    )
    assert conf.booking.state is BookingState.CONFIRMED
    assert conf.booking.payment_status is PaymentStatus.HELD

    payments.fail_next_capture = True
    sw1 = retry_pending_payment_settlements(
        repo=repo, registry=registry, payments=payments, notifier=notifier, clock=clock
    )
    assert sw1.deferred == 1 and sw1.flagged_manual_review == 0

    payments.fail_next_capture = True
    sw2 = retry_pending_payment_settlements(
        repo=repo, registry=registry, payments=payments, notifier=notifier, clock=clock
    )
    assert sw2.flagged_manual_review == 1
    final = repo.get_booking(retry.booking.booking_id)
    assert final.manual_review_required is True
    assert final.payment_status is PaymentStatus.HELD


def test_missing_hold_not_failed_while_lease_is_active() -> None:
    clock = FakeClock(BASE)
    repo = InMemoryRepository()
    trip = Trip(
        trip_id="t1",
        flight_number="AI101",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="tg_1",
    )
    repo.save_trip(
        trip,
        UserRules(max_price=Money("8000", "INR"), latest_arrival_utc=BASE + timedelta(hours=9)),
    )
    registry = ProviderRegistry(
        AppConfig(stale_booking_threshold_seconds=30, lease_ttl_seconds=120),
        flight_providers={
            "fake": FakeFlightProvider(
                [
                    Option(
                        option_id="f1",
                        provider="fake",
                        mode=TravelMode.FLIGHT,
                        carrier="IndiGo",
                        service_code="6E-1",
                        origin="DEL",
                        destination="BOM",
                        departure_utc=BASE + timedelta(hours=2),
                        arrival_utc=BASE + timedelta(hours=4),
                        price=Money("5000", "INR"),
                        seats_available=2,
                    )
                ]
            )
        },
        bus_providers={"fake": FakeBusProvider()},
    )
    payments = FakePayments()
    notifier = FakeNotifier()
    res = handle_cancellation(
        DisruptionEvent(
            event_id="ev1",
            trip_id="t1",
            flight_number="AI101",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=BASE,
        ),
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
    )
    leased = repo.claim_booking_lease(
        res.booking.booking_id, owner="worker_a", now_utc=BASE, lease_ttl_seconds=120
    )
    approved = leased.transition(
        BookingState.APPROVED,
        now_utc=BASE,
        payment_hold_ref="pay_hold_missing",
    )
    repo.save_booking(approved, expected_version=leased.version, lease_owner="worker_a")

    # Past stale threshold (60s > 30s) BUT lease is still active (60s < 120s)!
    clock.advance(seconds=60)
    assert recover_stale_approved_bookings(
        repo=repo, registry=registry, payments=payments, notifier=notifier, clock=clock
    ) == (0, 0, 0, 0)
    assert repo.get_booking(res.booking.booking_id).state is BookingState.APPROVED

    # Once lease expires (121s >= 120s), recovery safely marks FAILED with no hold found
    clock.advance(seconds=61)
    assert recover_stale_approved_bookings(
        repo=repo, registry=registry, payments=payments, notifier=notifier, clock=clock
    ) == (0, 1, 0, 0)
    assert repo.get_booking(res.booking.booking_id).state is BookingState.FAILED
