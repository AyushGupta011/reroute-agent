"""Mocked contract and unit tests for Stage 3 (NOT live external API proof)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import httpx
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
from app.adapters.aeroapi import AeroAPIFlightStatus
from app.adapters.callback_store import InMemoryCallbackStore
from app.adapters.mock_airline_provider import MockAirlineProvider
from app.adapters.system_clock import SystemClock
from app.adapters.telegram import (
    MAX_CALLBACK_BYTES,
    TelegramAPIError,
    TelegramNotifier,
    TelegramPoller,
    TelegramTokenRedactingFilter,
    configure_telegram_logging,
    redact_telegram_token,
)
from app.api.dependencies import AppContainer
from app.api.main import create_app
from app.api.rate_limit import RateLimiter
from app.domain import (
    AppConfig,
    ApprovalChannel,
    BookingState,
    DemoApprovalNotAllowedError,
    DisruptionEvent,
    Option,
    PaymentStatus,
    ProviderConfigError,
    TravelMode,
    Trip,
    UserRules,
    ValidationError,
)
from app.domain.money import Money
from app.ports.results import OfferRecheckResult
from app.settings import Settings
from app.usecases import (
    ProviderRegistry,
    book_option,
    handle_cancellation,
    mark_stale_bookings_unknown,
)

BASE = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
TRIP_DATE = date(2026, 12, 28)


def _opt(option_id: str = "f1", provider: str = "fake", price: str = "5000") -> Option:
    return Option(
        option_id=option_id,
        provider=provider,
        mode=TravelMode.FLIGHT,
        carrier="IndiGo",
        service_code=option_id.upper(),
        origin="DEL",
        destination="BOM",
        departure_utc=BASE + timedelta(hours=2),
        arrival_utc=BASE + timedelta(hours=4),
        price=Money(price, "INR"),
        seats_available=2,
    )


def _trip(trip_id: str = "t1", *, linked_tg: str = "42001", is_demo: bool = False) -> Trip:
    return Trip(
        trip_id=trip_id,
        flight_number="AI101",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id=linked_tg,
        is_demo=is_demo,
        session_id="sess_1" if is_demo else None,
    )


def _rules() -> UserRules:
    return UserRules(
        max_price=Money("8000", "INR"),
        latest_arrival_utc=BASE + timedelta(hours=10),
    )


def test_config_requires_lease_and_stale_exceed_timeout() -> None:
    with pytest.raises(ValidationError, match="lease_ttl_seconds"):
        AppConfig(
            provider_timeout_seconds=130,
            lease_ttl_seconds=130,
            stale_booking_threshold_seconds=180,
        )
    with pytest.raises(ValidationError, match="stale_booking_threshold_seconds"):
        AppConfig(
            provider_timeout_seconds=130,
            lease_ttl_seconds=180,
            stale_booking_threshold_seconds=120,
        )
    ok = Settings()
    assert ok.lease_ttl_seconds > ok.provider_timeout_seconds
    assert ok.stale_booking_threshold_seconds > ok.provider_timeout_seconds


def test_duffel_skipped_and_demo_web_allows_mock_only() -> None:
    from mock_airline.app import create_mock_airline_app

    reg = ProviderRegistry(AppConfig(flight_provider="duffel_test"))
    with pytest.raises(ProviderConfigError, match="duffel_test_"):
        reg.get_flight_provider()

    # mock_airline admin endpoints MUST be disabled (403) by default
    ma_default = TestClient(create_mock_airline_app())
    assert ma_default.post("/admin/faults", json={"mode": "timeout"}).status_code == 403
    assert ma_default.post("/admin/reset").status_code == 403
    assert ma_default.get("/admin/stats").status_code == 403

    clock = FakeClock(BASE)
    repo = InMemoryRepository()
    repo.save_trip(_trip(is_demo=True), _rules())
    ma = MockAirlineProvider(
        "http://mock.local",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "is_mock": True,
                    "offers": [
                        {
                            "offer_id": "ma_1",
                            "carrier": "MockAir",
                            "service_code": "MA-1",
                            "origin": "DEL",
                            "destination": "BOM",
                            "departure_utc": (BASE + timedelta(hours=2)).isoformat(),
                            "arrival_utc": (BASE + timedelta(hours=4)).isoformat(),
                            "price_amount": "5000.00",
                            "price_currency": "INR",
                            "seats_available": 2,
                        }
                    ],
                },
            )
            if req.url.path == "/v1/offers/search"
            else (
                httpx.Response(
                    200,
                    json={
                        "is_mock": True,
                        "available": True,
                        "offer": {
                            "offer_id": "ma_1",
                            "carrier": "MockAir",
                            "service_code": "MA-1",
                            "origin": "DEL",
                            "destination": "BOM",
                            "departure_utc": (BASE + timedelta(hours=2)).isoformat(),
                            "arrival_utc": (BASE + timedelta(hours=4)).isoformat(),
                            "price_amount": "5000.00",
                            "price_currency": "INR",
                            "seats_available": 2,
                        },
                    },
                )
                if req.method == "GET"
                else httpx.Response(
                    201,
                    json={
                        "is_mock": True,
                        "status": "confirmed",
                        "pnr": "MOCK-WEB1",
                    },
                )
            )
        ),
    )
    ma_reg = ProviderRegistry(
        AppConfig(demo_mode=True, flight_provider="mock_airline", bus_provider="fake"),
        flight_providers={"mock_airline": ma},
        bus_providers={"fake": FakeBusProvider()},
    )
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
        registry=ma_reg,
        notifier=FakeNotifier(),
        clock=clock,
    )

    # Wrong session rejected
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_wrong",
            repo=repo,
            registry=ma_reg,
            payments=FakePayments(),
            notifier=FakeNotifier(),
            clock=clock,
        )

    # Real provider MUST remain blocked even in demo mode with matching session
    real_reg = ProviderRegistry(
        AppConfig(demo_mode=True, flight_provider="real_airline", bus_provider="fake"),
        flight_providers={
            "real_airline": FakeFlightProvider(provider_name="real_airline"),
            "mock_airline": ma,
        },
        bus_providers={"fake": FakeBusProvider()},
    )
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_1",
            repo=repo,
            registry=real_reg,
            payments=FakePayments(),
            notifier=FakeNotifier(),
            clock=clock,
        )

    # demo_mode=False rejected
    prod_reg = ProviderRegistry(
        AppConfig(demo_mode=False, flight_provider="mock_airline", bus_provider="fake"),
        flight_providers={"mock_airline": ma},
        bus_providers={"fake": FakeBusProvider()},
    )
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_1",
            repo=repo,
            registry=prod_reg,
            payments=FakePayments(),
            notifier=FakeNotifier(),
            clock=clock,
        )

    # Non-demo trip rejected
    repo.save_trip(_trip(trip_id="t_nondemo", is_demo=False), _rules())
    nd_res = handle_cancellation(
        DisruptionEvent(
            event_id="ev_nd",
            trip_id="t_nondemo",
            flight_number="AI101",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=BASE,
        ),
        repo=repo,
        registry=ma_reg,
        notifier=FakeNotifier(),
        clock=clock,
    )
    with pytest.raises(DemoApprovalNotAllowedError):
        book_option(
            booking_id=nd_res.booking.booking_id,
            option_id="ma_1",
            channel=ApprovalChannel.DEMO_WEB,
            actor_id="visitor",
            session_id="sess_1",
            repo=repo,
            registry=ma_reg,
            payments=FakePayments(),
            notifier=FakeNotifier(),
            clock=clock,
        )

    # Matching session + demo_mode=True + demo trip + mock_airline SUCCEEDS
    ok = book_option(
        booking_id=res.booking.booking_id,
        option_id="ma_1",
        channel=ApprovalChannel.DEMO_WEB,
        actor_id="visitor",
        session_id="sess_1",
        repo=repo,
        registry=ma_reg,
        payments=FakePayments(),
        notifier=FakeNotifier(),
        clock=clock,
    )
    assert ok.status == "confirmed"
    assert ok.booking.provider_booking_ref == "MOCK-WEB1"
    ma.close()


def test_slow_provider_renews_lease_and_confirms() -> None:
    clock = SystemClock()
    now = clock.now_utc()
    repo = InMemoryRepository()
    trip = Trip(
        trip_id="t_slow",
        flight_number="AI101",
        flight_date=now.date(),
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=now + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="42001",
    )
    rules = UserRules(max_price=Money("8000", "INR"), latest_arrival_utc=now + timedelta(hours=10))
    repo.save_trip(trip, rules)
    opt = Option(
        option_id="slow_1",
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="SlowAir",
        service_code="SA-1",
        origin="DEL",
        destination="BOM",
        departure_utc=now + timedelta(hours=2),
        arrival_utc=now + timedelta(hours=4),
        price=Money("5000", "INR"),
        seats_available=2,
    )
    fp = FakeFlightProvider([opt])
    orig_book = fp.book_flight
    started = threading.Event()

    def slow_book(option, t, *, idempotency_key):
        started.set()
        time.sleep(2.4)  # Longer than lease_ttl_seconds=2!
        return orig_book(option, t, idempotency_key=idempotency_key)

    fp.book_flight = slow_book
    cfg = AppConfig(
        provider_timeout_seconds=1,
        lease_ttl_seconds=2,
        stale_booking_threshold_seconds=2,
    )
    registry = ProviderRegistry(
        cfg,
        flight_providers={"fake": fp},
        bus_providers={"fake": FakeBusProvider()},
    )
    payments = FakePayments()
    notifier = FakeNotifier()
    res = handle_cancellation(
        DisruptionEvent(
            event_id="ev_slow",
            trip_id="t_slow",
            flight_number="AI101",
            flight_date=now.date(),
            status="CANCELLED",
            occurred_at_utc=now,
        ),
        repo=repo,
        registry=registry,
        notifier=notifier,
        clock=clock,
    )

    book_res: list = []
    worker = threading.Thread(
        target=lambda: book_res.append(
            book_option(
                booking_id=res.booking.booking_id,
                option_id="slow_1",
                channel=ApprovalChannel.TELEGRAM,
                actor_id="42001",
                repo=repo,
                registry=registry,
                payments=payments,
                notifier=notifier,
                clock=clock,
            )
        )
    )
    worker.start()
    assert started.wait(timeout=3)
    time.sleep(2.1)  # Past initial 2s lease, while slow call is still running
    # Recovery MUST skip because heartbeat renewed the lease
    assert (
        mark_stale_bookings_unknown(
            repo=repo, registry=registry, notifier=notifier, clock=clock
        )
        == 0
    )
    worker.join(timeout=5)
    assert book_res and book_res[0].status == "confirmed"
    assert book_res[0].booking.payment_status is PaymentStatus.CAPTURED


def _make_tg_env():
    sent_messages: list[dict] = []
    edited_messages: list[dict] = []
    answered: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        if req.url.path.endswith("/sendMessage"):
            sent_messages.append(body)
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 100 + len(sent_messages)}},
            )
        if req.url.path.endswith("/editMessageText"):
            edited_messages.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 101}})
        if req.url.path.endswith("/answerCallbackQuery"):
            answered.append(body)
            return httpx.Response(200, json={"ok": True, "result": True})
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": []})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    clock = FakeClock(BASE)
    repo = InMemoryRepository()
    repo.save_trip(_trip(), _rules())
    fp = FakeFlightProvider([_opt("f1"), _opt("f2")])
    registry = ProviderRegistry(
        AppConfig(),
        flight_providers={"fake": fp},
        bus_providers={"fake": FakeBusProvider()},
    )
    payments = FakePayments()
    callbacks = InMemoryCallbackStore()
    notifier = TelegramNotifier(
        bot_token="123:TEST", callback_store=callbacks, transport=transport
    )
    poller = TelegramPoller(
        bot_token="123:TEST",
        callback_store=callbacks,
        repo=repo,
        registry=registry,
        payments=payments,
        notifier=notifier,
        clock=clock,
        transport=transport,
    )
    return {
        "clock": clock,
        "repo": repo,
        "flights": fp,
        "registry": registry,
        "payments": payments,
        "callbacks": callbacks,
        "notifier": notifier,
        "poller": poller,
        "sent": sent_messages,
        "edited": edited_messages,
        "answered": answered,
    }


def test_telegram_polling_wrong_user_repeated_tap_expired_forged_and_old_callback() -> None:
    env = _make_tg_env()
    res = handle_cancellation(
        DisruptionEvent(
            event_id="ev_tg1",
            trip_id="t1",
            flight_number="AI101",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=BASE,
        ),
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
    )
    buttons = env["sent"][0]["reply_markup"]["inline_keyboard"]
    cb_data = buttons[0][0]["callback_data"]
    assert len(cb_data.encode("utf-8")) <= MAX_CALLBACK_BYTES
    assert buttons[0][0]["text"].startswith("✅ Book ")
    assert env["sent"][0]["parse_mode"] == "HTML"
    assert "Mock data: no real booking or payment" in env["sent"][0]["text"]

    # Forged callback
    r_forged = env["poller"].handle_callback_query(
        {"id": "q1", "from": {"id": 42001}, "data": "ap:forged_token_xyz"}
    )
    assert r_forged.outcome == "forged"
    assert env["flights"].book_calls == []

    # Wrong user (must NOT consume the legitimate user's token!)
    r_wrong = env["poller"].handle_callback_query(
        {"id": "q2", "from": {"id": 99999}, "data": cb_data}
    )
    assert r_wrong.outcome == "wrong_user"
    assert env["flights"].book_calls == []

    # Legitimate user taps -> confirmed & original message edited with buttons removed
    r_ok = env["poller"].handle_callback_query(
        {"id": "q3", "from": {"id": 42001}, "data": cb_data}
    )
    assert r_ok.outcome == "confirmed"
    assert len(env["flights"].book_calls) == 1
    assert len(env["edited"]) == 1
    assert env["edited"][0]["reply_markup"] == {"inline_keyboard": []}
    assert "Booking confirmed" in env["edited"][0]["text"]

    # Repeated tap -> short toast ONLY, no new message and no edit
    sent_before = len(env["sent"])
    edited_before = len(env["edited"])
    r_rep = env["poller"].handle_callback_query(
        {"id": "q4", "from": {"id": 42001}, "data": cb_data}
    )
    assert r_rep.outcome == "repeated_tap"
    assert len(env["flights"].book_calls) == 1
    assert len(env["sent"]) == sent_before
    assert len(env["edited"]) == edited_before
    assert env["answered"][-1]["show_alert"] is False

    # Old callback after price change re-prompt
    env2 = _make_tg_env()
    handle_cancellation(
        DisruptionEvent(
            event_id="ev_tg2",
            trip_id="t1",
            flight_number="AI101",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=BASE,
        ),
        repo=env2["repo"],
        registry=env2["registry"],
        notifier=env2["notifier"],
        clock=env2["clock"],
    )
    old_f1 = env2["sent"][0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    old_f2 = env2["sent"][0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
    raised = replace(env2["flights"].offers["f1"], price=Money("5900", "INR"))
    env2["flights"].recheck_overrides["f1"] = OfferRecheckResult(available=True, option=raised)
    env2["clock"].advance(seconds=30)
    r_price = env2["poller"].handle_callback_query(
        {"id": "q5", "from": {"id": 42001}, "data": old_f1}
    )
    assert r_price.outcome == "price_changed"
    # Tapping old_f2 from the previous round MUST be rejected as old_callback
    r_old = env2["poller"].handle_callback_query(
        {"id": "q6", "from": {"id": 42001}, "data": old_f2}
    )
    assert r_old.outcome == "old_callback"
    assert env2["payments"].hold_calls == []

    # Expired approval
    env3 = _make_tg_env()
    r3 = handle_cancellation(
        DisruptionEvent(
            event_id="ev_tg3",
            trip_id="t1",
            flight_number="AI101",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=BASE,
        ),
        repo=env3["repo"],
        registry=env3["registry"],
        notifier=env3["notifier"],
        clock=env3["clock"],
    )
    cb3 = env3["sent"][0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    env3["clock"].advance(minutes=11)
    r_exp = env3["poller"].handle_callback_query(
        {"id": "q7", "from": {"id": 42001}, "data": cb3}
    )
    assert r_exp.outcome == "expired"
    assert env3["repo"].get_booking(r3.booking.booking_id).state is BookingState.EXPIRED

    # poll_once offset advancement
    updates_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 55,
                        "callback_query": {
                            "id": "q9",
                            "from": {"id": 42001},
                            "data": "bad:data",
                        },
                    }
                ],
            },
        )
        if req.url.path.endswith("/getUpdates")
        else httpx.Response(200, json={"ok": True, "result": True})
    )
    p = TelegramPoller(
        bot_token="123:TEST",
        callback_store=env3["callbacks"],
        repo=env3["repo"],
        registry=env3["registry"],
        payments=env3["payments"],
        notifier=env3["notifier"],
        clock=env3["clock"],
        transport=updates_transport,
    )
    next_off, results = p.poll_once(offset=50)
    assert next_off == 56
    assert [r.outcome for r in results] == ["forged"]
    assert res.booking is not None


def test_aeroapi_disabled_without_key_and_mocked_cancellation() -> None:
    disabled = AeroAPIFlightStatus(api_key="")
    assert disabled.enabled is False
    assert disabled.check_status(_trip()) is None
    assert disabled.poll_cancellations([_trip()]) == []

    seen_headers: dict[str, str] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen_headers["x-apikey"] = req.headers.get("x-apikey", "")
        return httpx.Response(
            200,
            json={
                "flights": [
                    {
                        "fa_flight_id": "AI101-12345",
                        "scheduled_out": "2026-12-28T05:00:00Z",
                        "cancelled": True,
                        "status": "Cancelled",
                    }
                ]
            },
        )

    client = AeroAPIFlightStatus(api_key="test-key", transport=httpx.MockTransport(handler))
    assert client.enabled is True
    ev = client.check_status(_trip())
    assert ev is not None
    assert ev.status == "CANCELLED"
    assert ev.event_id == "aeroapi_AI101-12345_cancelled"
    assert seen_headers["x-apikey"] == "test-key"


def test_api_labels_mock_providers() -> None:
    cfg = Settings(flight_provider="mock_airline", bus_provider="fake")
    repo = InMemoryRepository()
    c = AppContainer(
        settings=cfg,
        repo=repo,
        payments=FakePayments(),
        notifier=FakeNotifier(),
        clock=FakeClock(BASE),
        registry=ProviderRegistry(
            cfg.to_domain_config(),
            flight_providers={"mock_airline": FakeFlightProvider(provider_name="mock_airline")},
            bus_providers={"fake": FakeBusProvider()},
        ),
        preference_parser=None,
        rate_limiter=RateLimiter(requests_per_minute=60),
    )
    client = TestClient(create_app(c))
    resp = client.post(
        "/trips",
        json={
            "flight_number": "AI101",
            "flight_date": TRIP_DATE.isoformat(),
            "origin": "DEL",
            "destination": "BOM",
            "scheduled_arrival_utc": (BASE + timedelta(hours=3)).isoformat(),
            "user_id": "u1",
            "is_demo": False,
            "rules": {
                "max_price_amount": "8000",
                "max_price_currency": "INR",
                "latest_arrival_utc": (BASE + timedelta(hours=10)).isoformat(),
                "allowed_modes": ["FLIGHT", "BUS"],
                "buffer_minutes": 30,
            },
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert "MOCK" in body["data_source_notice"]
    assert body["flight_provider"] == "mock_airline"
    h = client.get("/health").json()
    assert h["mock_mode"] is True
    assert h["telegram_enabled"] is False
    assert h["aeroapi_enabled"] is False


def test_telegram_token_never_leaks_in_logs_or_errors(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    secret_token = "987654321:AAFakeSecretToken_xyz123"
    assert secret_token not in redact_telegram_token(
        f"https://api.telegram.org/bot{secret_token}/sendMessage", secret_token
    )
    assert secret_token not in redact_telegram_token(
        f"https://api.telegram.org/file/bot{secret_token}/photos/1.jpg"
    )
    assert "<REDACTED>" in redact_telegram_token(
        f"POST https://api.telegram.org/bot{secret_token}/getUpdates failed"
    )

    configure_telegram_logging(secret_token)
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING

    def failing_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/getUpdates"):
            raise httpx.ConnectError(f"failed connecting to {req.url}")
        return httpx.Response(500, text="upstream error", request=req)

    transport = httpx.MockTransport(failing_handler)
    callbacks = InMemoryCallbackStore()
    notifier = TelegramNotifier(
        bot_token=secret_token, callback_store=callbacks, transport=transport
    )
    repo = InMemoryRepository()
    trip = _trip(linked_tg="42001")
    repo.save_trip(trip, _rules())
    clock = FakeClock(BASE)
    poller = TelegramPoller(
        bot_token=secret_token,
        callback_store=callbacks,
        repo=repo,
        registry=ProviderRegistry(
            AppConfig(),
            flight_providers={"fake": FakeFlightProvider([_opt()])},
            bus_providers={"fake": FakeBusProvider()},
        ),
        payments=FakePayments(),
        notifier=notifier,
        clock=clock,
        transport=transport,
    )

    with caplog.at_level(logging.DEBUG):
        # 1. Notifier 500 error must redact token and detach unredacted __cause__
        with pytest.raises(TelegramAPIError) as exc_send:
            notifier.send_expired(
                trip,
                handle_cancellation(
                    DisruptionEvent(
                        event_id="ev_tok",
                        trip_id=trip.trip_id,
                        flight_number="AI101",
                        flight_date=TRIP_DATE,
                        status="CANCELLED",
                        occurred_at_utc=BASE,
                    ),
                    repo=repo,
                    registry=ProviderRegistry(
                        AppConfig(),
                        flight_providers={"fake": FakeFlightProvider()},
                        bus_providers={"fake": FakeBusProvider()},
                    ),
                    notifier=FakeNotifier(),
                    clock=clock,
                ).booking,
            )
        assert secret_token not in str(exc_send.value)
        assert secret_token not in repr(exc_send.value)
        assert exc_send.value.__cause__ is None

        # 2. Poller ConnectError must redact token and detach __cause__
        with pytest.raises(TelegramAPIError) as exc_poll:
            poller.poll_once()
        assert secret_token not in str(exc_poll.value)
        assert exc_poll.value.__cause__ is None

        # 3. _answer_callback 500 warning log must not contain token
        poller.handle_callback_query(
            {"id": "cb_err", "from": {"id": 42001}, "data": "ap:forged"}
        )

        # 4. Logging filter strips tokens even when a logger logs the raw URL directly
        test_logger = logging.getLogger("telegram_leak_check")
        test_logger.addFilter(TelegramTokenRedactingFilter(secret_token))
        test_logger.error(
            "HTTP Request: POST https://api.telegram.org/bot%s/sendMessage", secret_token
        )

    assert secret_token not in caplog.text


def test_telegram_html_formatting_escaping_and_button_removal() -> None:
    from app.domain.models import Booking
    from app.domain.ranking import RankedOption

    sent: list[dict] = []
    edited: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        if req.url.path.endswith("/sendMessage"):
            sent.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})
        if req.url.path.endswith("/editMessageText"):
            edited.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})
        if req.url.path.endswith("/answerCallbackQuery"):
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404)

    callbacks = InMemoryCallbackStore()
    fmt_repo = InMemoryRepository()
    fmt_trip = Trip(
        trip_id="t_fmt",
        flight_number="AI101",
        flight_date=date(2026, 12, 27),
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=datetime(2026, 12, 27, 13, 0, tzinfo=UTC),
        user_id="u1",
        linked_telegram_user_id="42001",
    )
    fmt_repo.save_trip(
        fmt_trip,
        UserRules(
            max_price=Money("8000", "INR"),
            latest_arrival_utc=datetime(2026, 12, 27, 23, 0, tzinfo=UTC),
            buffer_minutes=30,
        ),
    )
    notifier = TelegramNotifier(
        bot_token="123:FMT",
        callback_store=callbacks,
        repo=fmt_repo,
        transport=httpx.MockTransport(handler),
    )

    trip = fmt_trip
    # 13:28 UTC = 18:58 IST; 15:58 UTC + 30m d2d = 16:28 UTC = 21:58 IST
    flt_opt = Option(
        option_id="flt_1",
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="IndiGo (mock)",
        service_code="6E-204",
        origin="DEL",
        destination="BOM",
        departure_utc=datetime(2026, 12, 27, 13, 28, tzinfo=UTC),
        arrival_utc=datetime(2026, 12, 27, 15, 58, tzinfo=UTC),
        price=Money("5400.00", "INR"),
        seats_available=2,
        transfers=0,
    )
    # Bus arriving next day: 18:00 UTC = 23:30 IST, + 2h = 20:00 UTC = 01:30 (28 Dec) IST
    bus_opt = Option(
        option_id="bus_1",
        provider="fake",
        mode=TravelMode.BUS,
        carrier="VRL <Sleeper> & Co",
        service_code='VRL-"11"',
        origin="DEL",
        destination="BOM",
        departure_utc=datetime(2026, 12, 27, 18, 0, tzinfo=UTC),
        arrival_utc=datetime(2026, 12, 27, 19, 30, tzinfo=UTC),
        price=Money("2200.00", "INR"),
        seats_available=3,
        transfers=1,
        transfer_from_dest_minutes=30,
    )
    ranked = [
        RankedOption(
            option=flt_opt,
            converted_price=flt_opt.price,
            door_to_door_arrival_utc=datetime(2026, 12, 27, 16, 28, tzinfo=UTC),
        ),
        RankedOption(
            option=bus_opt,
            converted_price=bus_opt.price,
            door_to_door_arrival_utc=datetime(2026, 12, 27, 20, 0, tzinfo=UTC),
        ),
    ]
    now = datetime(2026, 12, 27, 11, 29, tzinfo=UTC)
    booking = Booking(
        booking_id="bkg_fmt",
        disruption_id="dis_fmt",
        trip_id=trip.trip_id,
        user_id=trip.user_id,
        state=BookingState.SEARCHED,
        idempotency_key="idem_fmt",
        created_at_utc=now,
        updated_at_utc=now,
        approval_expires_at_utc=datetime(2026, 12, 27, 11, 39, tzinfo=UTC),  # 17:09 IST
        available_options=(flt_opt, bus_opt),
    )

    notifier.send_options(trip, booking, ranked, "ignored raw explanation")
    msg = sent[0]
    assert msg["parse_mode"] == "HTML"
    text = msg["text"]
    assert "✈️ <b>Flight AI101 cancelled</b>" in text
    assert "DEL → BOM · 27 Dec" in text
    assert "<b>1. IndiGo 6E-204</b> ✈️" in text
    assert "🕒 18:58 departure · 21:58 at destination" in text
    assert "💰 ₹5,400 · Direct" in text
    assert "🚌" in text
    assert "01:30 (28 Dec) at destination" in text
    assert "1 transfer" in text
    assert "⏳ Approve by 17:09 IST" in text
    assert "🧪 <i>Mock data: no real booking or payment</i>" in text
    # Strict HTML escaping on dynamic carrier/service_code
    assert "<Sleeper>" not in text
    assert "VRL &lt;Sleeper&gt; &amp; Co" in text
    assert "VRL-&quot;11&quot;" in text

    # One button per row
    kb = msg["reply_markup"]["inline_keyboard"]
    assert len(kb) == 2 and len(kb[0]) == 1 and len(kb[1]) == 1
    assert kb[0][0]["text"] == "✅ Book IndiGo · ₹5,400"
    assert kb[1][0]["text"] == "✅ Book VRL <Sleeper> & Co · ₹2,200"

    # Confirmation edits original message, shows option & escaped ref, removes buttons
    confirmed = booking.transition(BookingState.APPROVED, now_utc=now).transition(
        BookingState.PAYMENT_HELD, now_utc=now, payment_status=PaymentStatus.HELD
    ).transition(BookingState.BOOKING, now_utc=now).transition(
        BookingState.CONFIRMED,
        now_utc=now,
        selected_option=flt_opt,
        quoted_price=flt_opt.price,
        provider_booking_ref="FLT-<X>&1",
        payment_status=PaymentStatus.CAPTURED,
    )
    notifier.send_booking_confirmed(trip, confirmed)
    assert len(edited) == 1
    assert edited[0]["message_id"] == 777
    assert edited[0]["parse_mode"] == "HTML"
    assert edited[0]["reply_markup"] == {"inline_keyboard": []}
    assert "IndiGo 6E-204" in edited[0]["text"]
    assert "18:58 departure · 21:58 at destination" in edited[0]["text"]
    assert "<code>FLT-&lt;X&gt;&amp;1</code>" in edited[0]["text"]
    assert (
        "DEL → BOM · 27 Dec\n\n<b>IndiGo 6E-204</b> ✈️\n"
        "🕒 18:58 departure · 21:58 at destination\n"
        "💰 ₹5,400\n\n"
        "🎫 Reference: <code>FLT-&lt;X&gt;&amp;1</code>\n\n"
        "🧪 <i>Mock data: no real booking or payment</i>"
    ) in edited[0]["text"]

    # Expiry edits original message and removes buttons (using remember_message fallback too)
    notifier.remember_message("bkg_exp", "42001", 888)
    expired = Booking(
        booking_id="bkg_exp",
        disruption_id="dis_exp",
        trip_id=trip.trip_id,
        user_id=trip.user_id,
        state=BookingState.EXPIRED,
        idempotency_key="idem_exp",
        created_at_utc=now,
        updated_at_utc=now,
    )
    notifier.send_expired(trip, expired)
    assert len(edited) == 2
    assert edited[1]["message_id"] == 888
    assert edited[1]["reply_markup"] == {"inline_keyboard": []}
    assert "Approval expired" in edited[1]["text"]

    # UNKNOWN message contains exact requested phrase
    unk = Booking(
        booking_id="bkg_unk",
        disruption_id="dis_unk",
        trip_id=trip.trip_id,
        user_id=trip.user_id,
        state=BookingState.UNKNOWN,
        idempotency_key="idem_unk",
        created_at_utc=now,
        updated_at_utc=now,
        payment_status=PaymentStatus.HELD,
    )
    notifier.send_booking_unknown(trip, unk)
    assert "Checking your booking, please don't book again" in sent[-1]["text"]

    # FAILED message escapes reason and states simulated payment outcome
    for pay_status, expected_phrase in (
        (PaymentStatus.RELEASED, "hold was released"),
        (PaymentStatus.REFUNDED, "was refunded"),
        (PaymentStatus.NONE, "No simulated payment"),
        (PaymentStatus.HELD, "pending release"),
    ):
        failed = Booking(
            booking_id="bkg_fail",
            disruption_id="dis_fail",
            trip_id=trip.trip_id,
            user_id=trip.user_id,
            state=BookingState.FAILED,
            idempotency_key="idem_fail",
            created_at_utc=now,
            updated_at_utc=now,
            payment_status=pay_status,
        )
        notifier.send_booking_failed(trip, failed, "<b>Seat</b> gone & full")
        assert "&lt;b&gt;Seat&lt;/b&gt; gone &amp; full" in sent[-1]["text"]
        assert expected_phrase in sent[-1]["text"]


