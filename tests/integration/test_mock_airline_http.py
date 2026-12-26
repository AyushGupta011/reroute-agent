"""Real local HTTP integration tests against the standalone mock_airline FastAPI service.

NOTE: These test our real HTTP adapter against the real local mock_airline service —
they are NOT proof of live external airline APIs (e.g. Duffel).
"""

from __future__ import annotations

import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn

from app.adapters import (
    FakeBusProvider,
    FakeNotifier,
    FakePayments,
    InMemoryRepository,
)
from app.adapters.mock_airline_provider import MockAirlineProvider
from app.adapters.system_clock import SystemClock
from app.domain import (
    AppConfig,
    ApprovalChannel,
    BookingState,
    DisruptionEvent,
    PaymentStatus,
    Trip,
    UserRules,
)
from app.domain.money import Money
from app.usecases import (
    ProviderRegistry,
    book_option,
    handle_cancellation,
    mark_stale_bookings_unknown,
    reconcile_unknown_bookings,
)
from mock_airline.app import create_mock_airline_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def mock_airline_url():
    port = _free_port()
    app = create_mock_airline_app(admin_enabled=True)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    with httpx.Client(trust_env=False, timeout=2.0) as client:
        for _ in range(40):
            try:
                if client.get(f"{url}/health").status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("mock_airline server failed to start")
    yield url
    server.should_exit = True
    thread.join(timeout=3)


def _setup(
    mock_airline_url: str,
    *,
    client_timeout: float = 2.0,
    lease_ttl: int = 10,
    cfg_provider_timeout: int | None = None,
):
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        c.post(f"{mock_airline_url}/admin/reset").raise_for_status()
    clock = SystemClock()
    now = clock.now_utc()
    repo = InMemoryRepository()
    trip = Trip(
        trip_id="trp_ma_1",
        flight_number="AI101",
        flight_date=now.date(),
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=now + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="tg_100",
    )
    rules = UserRules(
        max_price=Money("8000", "INR"),
        latest_arrival_utc=now + timedelta(hours=12),
    )
    repo.save_trip(trip, rules)
    ma = MockAirlineProvider(mock_airline_url, timeout_seconds=client_timeout)
    cfg = AppConfig(
        flight_provider="mock_airline",
        bus_provider="fake",
        provider_timeout_seconds=(
            cfg_provider_timeout
            if cfg_provider_timeout is not None
            else max(1, int(client_timeout))
        ),
        lease_ttl_seconds=lease_ttl,
        stale_booking_threshold_seconds=lease_ttl,
        max_status_checks=2,
    )
    registry = ProviderRegistry(
        cfg, flight_providers={"mock_airline": ma}, bus_providers={"fake": FakeBusProvider()}
    )
    payments = FakePayments()
    notifier = FakeNotifier()
    return {
        "clock": clock,
        "repo": repo,
        "trip": trip,
        "rules": rules,
        "ma": ma,
        "registry": registry,
        "payments": payments,
        "notifier": notifier,
        "url": mock_airline_url,
    }


def _set_fault(url: str, **payload) -> None:
    with httpx.Client(trust_env=False, timeout=5.0) as c:
        c.post(f"{url}/admin/faults", json=payload).raise_for_status()


def _cancel(env, event_id: str = "ev_ma_1"):
    return handle_cancellation(
        DisruptionEvent(
            event_id=event_id,
            trip_id=env["trip"].trip_id,
            flight_number="AI101",
            flight_date=env["trip"].flight_date,
            status="CANCELLED",
            occurred_at_utc=datetime.now(UTC),
        ),
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
    )


def test_mock_airline_normal_and_idempotency(mock_airline_url: str) -> None:
    env = _setup(mock_airline_url)
    try:
        res = _cancel(env)
        assert res.booking.state is BookingState.SEARCHED
        assert [r.option.option_id for r in res.ranked_options] == [
            "ma_6e_301",
            "ma_ai_804",
            "ma_uk_912",
        ]
        booked = book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        assert booked.status == "confirmed"
        assert booked.booking.provider_booking_ref.startswith("MOCK-")
        assert booked.booking.payment_status is PaymentStatus.CAPTURED

        dup = book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        assert dup.status == "already_processed"
        with httpx.Client(trust_env=False, timeout=5.0) as c:
            stats = c.get(f"{mock_airline_url}/admin/stats").json()
        assert stats["book_calls"] == 1
    finally:
        env["ma"].close()


def test_mock_airline_price_change_and_sold_out(mock_airline_url: str) -> None:
    env = _setup(mock_airline_url)
    try:
        res = _cancel(env)
        _set_fault(
            mock_airline_url,
            offer_id="ma_6e_301",
            mode="price_change",
            new_price_amount="5950.00",
        )
        changed = book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        assert changed.status == "price_changed"
        assert changed.booking.state is BookingState.SEARCHED
        assert env["payments"].hold_calls == []

        _set_fault(mock_airline_url, offer_id="ma_6e_301", mode="sold_out")
        gone = book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        assert gone.status == "option_unavailable"
        assert "ma_6e_301" not in [o.option_id for o in gone.booking.available_options]
        assert env["payments"].hold_calls == []
    finally:
        env["ma"].close()


def test_mock_airline_rejection_releases_payment(mock_airline_url: str) -> None:
    env = _setup(mock_airline_url)
    try:
        res = _cancel(env)
        _set_fault(mock_airline_url, offer_id="ma_6e_301", mode="rejection", detail="Fare expired")
        rejected = book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        assert rejected.status == "failed"
        assert rejected.booking.state is BookingState.FAILED
        assert rejected.booking.payment_status is PaymentStatus.RELEASED
    finally:
        env["ma"].close()


def test_mock_airline_timeout_late_success_and_manual_review(mock_airline_url: str) -> None:
    # Timeout (not booked) -> STILL_UNKNOWN -> manual review after max_status_checks
    env = _setup(mock_airline_url, client_timeout=0.3, lease_ttl=5)
    try:
        res = _cancel(env)
        _set_fault(mock_airline_url, offer_id="ma_6e_301", mode="timeout", delay_seconds=0.6)
        unk = book_option(
            booking_id=res.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        assert unk.status == "unknown"
        assert unk.booking.payment_status is PaymentStatus.HELD
        reconcile_unknown_bookings(
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        reconcile_unknown_bookings(
            repo=env["repo"],
            registry=env["registry"],
            payments=env["payments"],
            notifier=env["notifier"],
            clock=env["clock"],
        )
        final = env["repo"].get_booking(res.booking.booking_id)
        assert final.state is BookingState.UNKNOWN
        assert final.manual_review_required is True
        assert final.payment_status is PaymentStatus.HELD
    finally:
        env["ma"].close()

    # Late success -> times out inline -> UNKNOWN -> lookup finds confirmed PNR -> CONFIRMED
    env2 = _setup(mock_airline_url, client_timeout=0.3, lease_ttl=5)
    try:
        res2 = _cancel(env2, event_id="ev_late")
        _set_fault(mock_airline_url, offer_id="ma_6e_301", mode="late_success", delay_seconds=0.6)
        unk2 = book_option(
            booking_id=res2.booking.booking_id,
            option_id="ma_6e_301",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=env2["repo"],
            registry=env2["registry"],
            payments=env2["payments"],
            notifier=env2["notifier"],
            clock=env2["clock"],
        )
        assert unk2.status == "unknown"
        assert unk2.booking.payment_status is PaymentStatus.HELD

        summary = reconcile_unknown_bookings(
            repo=env2["repo"],
            registry=env2["registry"],
            payments=env2["payments"],
            notifier=env2["notifier"],
            clock=env2["clock"],
        )
        assert summary.confirmed == 1
        rec = env2["repo"].get_booking(res2.booking.booking_id)
        assert rec.state is BookingState.CONFIRMED
        assert rec.provider_booking_ref.startswith("MOCK-")
        assert rec.payment_status is PaymentStatus.CAPTURED
    finally:
        env2["ma"].close()


def test_mock_airline_slow_response_renews_lease(mock_airline_url: str) -> None:
    env = _setup(
        mock_airline_url,
        client_timeout=5.0,
        lease_ttl=2,
        cfg_provider_timeout=1,
    )
    try:
        res = _cancel(env, event_id="ev_slow_ma")
        _set_fault(mock_airline_url, offer_id="ma_6e_301", mode="slow_success", delay_seconds=2.5)
        out: list = []
        t = threading.Thread(
            target=lambda: out.append(
                book_option(
                    booking_id=res.booking.booking_id,
                    option_id="ma_6e_301",
                    channel=ApprovalChannel.TELEGRAM,
                    actor_id="tg_100",
                    repo=env["repo"],
                    registry=env["registry"],
                    payments=env["payments"],
                    notifier=env["notifier"],
                    clock=env["clock"],
                )
            )
        )
        t.start()
        time.sleep(2.1)
        assert (
            mark_stale_bookings_unknown(
                repo=env["repo"],
                registry=env["registry"],
                notifier=env["notifier"],
                clock=env["clock"],
            )
            == 0
        )
        t.join(timeout=6)
        assert out and out[0].status == "confirmed"
        assert out[0].booking.payment_status is PaymentStatus.CAPTURED
    finally:
        env["ma"].close()
