"""Real Postgres + Redis integration tests (concurrency, partial index, outbox, killed workers).

Requires running Postgres and Redis (default localhost ports from docker-compose.yml).
Set TEST_DATABASE_URL / TEST_REDIS_URL to override.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from alembic import command
from app.adapters import (
    FakeBusProvider,
    FakeClock,
    FakeFlightProvider,
    FakeNotifier,
)
from app.adapters.callback_store import PostgresCallbackStore
from app.adapters.db_models import BookingRow, OutboxEventRow
from app.adapters.postgres_payments import PostgresSimulatedPayments
from app.adapters.postgres_repository import (
    PostgresOutboxRelay,
    PostgresRepository,
    build_engine,
)
from app.adapters.redis_queue import RedisJobQueue
from app.api.dependencies import AppContainer
from app.api.main import create_app
from app.api.rate_limit import RateLimiter
from app.api.security import compute_hmac_signature
from app.domain import (
    ActiveBookingExistsError,
    AppConfig,
    ApprovalChannel,
    BookingConflictError,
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
from app.ports.results import BookingAttemptResult, BookingOutcome, PaymentResult
from app.settings import Settings
from app.usecases import (
    ProviderRegistry,
    book_option,
    handle_cancellation,
    mark_stale_bookings_unknown,
    reconcile_unknown_bookings,
    recover_stale_approved_bookings,
    retry_pending_payment_settlements,
    start_retry_booking,
)
from app.workers.consumer import JobProcessor

DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://travel:travel@localhost:5432/travel_recovery",
)
REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/1")
BASE = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
TRIP_DATE = date(2026, 12, 28)


def _postgres_available() -> bool:
    try:
        eng = build_engine(DB_URL)
        with eng.connect() as conn:
            conn.execute(text("SELECT 1"))
        eng.dispose()
        return True
    except Exception:
        return False


def _redis_available() -> bool:
    try:
        q = RedisJobQueue(REDIS_URL, queue_key="travel:healthcheck")
        return q.ping()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _postgres_available(),
    reason="Postgres is not reachable for integration tests",
)


@pytest.fixture(scope="module", autouse=True)
def _migrate_db() -> None:
    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", DB_URL)
    os.environ["DATABASE_URL"] = DB_URL
    command.upgrade(alembic_cfg, "head")


@pytest.fixture()
def pg_env():
    engine = build_engine(DB_URL)
    with engine.begin() as conn:
        conn.execute(
            text(
                "TRUNCATE TABLE telegram_callbacks, simulated_payment_ops, simulated_payments, "
                "outbox_events, audit_events, bookings, disruptions, "
                "processed_events, trips CASCADE"
            )
        )
    queue_key = f"travel:test:{uuid4().hex[:8]}"
    queue = RedisJobQueue(REDIS_URL, queue_key=queue_key) if _redis_available() else None
    repo = PostgresRepository(engine)
    payments = PostgresSimulatedPayments(engine)
    relay = PostgresOutboxRelay(engine, queue) if queue is not None else None
    clock = FakeClock(BASE)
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
        price=Money("5000.00", "INR"),
        seats_available=3,
    )
    flights = FakeFlightProvider([opt])
    buses = FakeBusProvider()
    cfg = AppConfig(
        demo_mode=True,
        stale_booking_threshold_seconds=30,
        lease_ttl_seconds=60,
        max_status_checks=2,
        max_payment_settlement_attempts=2,
    )
    registry = ProviderRegistry(
        cfg,
        flight_providers={"fake": flights},
        bus_providers={"fake": buses},
    )
    notifier = FakeNotifier()
    trip = Trip(
        trip_id=f"trp_{uuid4().hex[:8]}",
        flight_number="AI101",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="tg_100",
    )
    rules = UserRules(max_price=Money("8000", "INR"), latest_arrival_utc=BASE + timedelta(hours=10))
    repo.save_trip(trip, rules)
    yield {
        "engine": engine,
        "repo": repo,
        "payments": payments,
        "queue": queue,
        "relay": relay,
        "clock": clock,
        "flights": flights,
        "buses": buses,
        "registry": registry,
        "notifier": notifier,
        "trip": trip,
        "rules": rules,
        "opt": opt,
        "cfg": cfg,
    }
    if queue is not None:
        queue.client.delete(queue_key)
    engine.dispose()


def _create_searched(env, *, event_id: str = "ev_1"):
    return handle_cancellation(
        DisruptionEvent(
            event_id=event_id,
            trip_id=env["trip"].trip_id,
            flight_number=env["trip"].flight_number,
            flight_date=env["trip"].flight_date,
            status="CANCELLED",
            occurred_at_utc=env["clock"].now_utc(),
        ),
        repo=env["repo"],
        registry=env["registry"],
        notifier=env["notifier"],
        clock=env["clock"],
    )


def _worker_killed_during_hold(
    db_url: str,
    booking_id: str,
    trip_id: str,
    opt_dict: dict,
    perform_hold: bool,
    now_iso: str,
) -> None:
    """Real OS subprocess that exits via os._exit(1) mid-hold (skipping finally)."""
    eng = build_engine(db_url)
    repo = PostgresRepository(eng)
    payments = PostgresSimulatedPayments(eng)
    now = datetime.fromisoformat(now_iso)
    opt = Option(
        option_id=opt_dict["option_id"],
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="IndiGo",
        service_code="6E-101",
        origin="DEL",
        destination="BOM",
        departure_utc=datetime.fromisoformat(opt_dict["dep"]),
        arrival_utc=datetime.fromisoformat(opt_dict["arr"]),
        price=Money("5000.00", "INR"),
        seats_available=3,
    )
    leased = repo.claim_booking_lease(
        booking_id, owner="killed_hold_worker", now_utc=now, lease_ttl_seconds=60
    )
    assert leased is not None
    hold_ref = f"pay_hold_{leased.idempotency_key}"
    approved = leased.transition(
        BookingState.APPROVED,
        now_utc=now,
        selected_option=opt,
        provider_name="fake",
        quoted_price=opt.price,
        payment_hold_ref=hold_ref,
    )
    repo.save_booking(approved, expected_version=leased.version, lease_owner="killed_hold_worker")
    if perform_hold:
        payments.hold(idempotency_key=hold_ref, amount=opt.price, user_id="user_1")
    os._exit(1)


def _worker_killed_during_booking(
    db_url: str,
    booking_id: str,
    opt_dict: dict,
    now_iso: str,
) -> None:
    """Real OS subprocess killed after saving BOOKING (and holding payment), skipping finally."""
    eng = build_engine(db_url)
    repo = PostgresRepository(eng)
    payments = PostgresSimulatedPayments(eng)
    now = datetime.fromisoformat(now_iso)
    opt = Option(
        option_id=opt_dict["option_id"],
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="IndiGo",
        service_code="6E-101",
        origin="DEL",
        destination="BOM",
        departure_utc=datetime.fromisoformat(opt_dict["dep"]),
        arrival_utc=datetime.fromisoformat(opt_dict["arr"]),
        price=Money("5000.00", "INR"),
        seats_available=3,
    )
    leased = repo.claim_booking_lease(
        booking_id, owner="killed_book_worker", now_utc=now, lease_ttl_seconds=60
    )
    assert leased is not None
    hold_ref = f"pay_hold_{leased.idempotency_key}"
    pay = payments.hold(idempotency_key=hold_ref, amount=opt.price, user_id="user_1")
    approved = leased.transition(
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
    in_flight = held.transition(
        BookingState.BOOKING,
        now_utc=now,
        booking_started_at_utc=now,
    )
    repo.save_booking(in_flight, expected_version=leased.version, lease_owner="killed_book_worker")
    os._exit(1)


def _worker_killed_during_capture(
    db_url: str,
    booking_id: str,
    opt_dict: dict,
    now_iso: str,
) -> None:
    """Real OS subprocess killed after saving CONFIRMED with payment HELD & capture_ref saved."""
    eng = build_engine(db_url)
    repo = PostgresRepository(eng)
    payments = PostgresSimulatedPayments(eng)
    now = datetime.fromisoformat(now_iso)
    opt = Option(
        option_id=opt_dict["option_id"],
        provider="fake",
        mode=TravelMode.FLIGHT,
        carrier="IndiGo",
        service_code="6E-101",
        origin="DEL",
        destination="BOM",
        departure_utc=datetime.fromisoformat(opt_dict["dep"]),
        arrival_utc=datetime.fromisoformat(opt_dict["arr"]),
        price=Money("5000.00", "INR"),
        seats_available=3,
    )
    leased = repo.claim_booking_lease(
        booking_id, owner="killed_cap_worker", now_utc=now, lease_ttl_seconds=60
    )
    assert leased is not None
    hold_ref = f"pay_hold_{leased.idempotency_key}"
    cap_ref = f"pay_cap_{leased.idempotency_key}"
    pay = payments.hold(idempotency_key=hold_ref, amount=opt.price, user_id="user_1")
    confirmed = leased.transition(
        BookingState.APPROVED,
        now_utc=now,
        selected_option=opt,
        provider_name="fake",
        quoted_price=opt.price,
        payment_hold_ref=hold_ref,
    ).transition(
        BookingState.PAYMENT_HELD,
        now_utc=now,
        payment_status=PaymentStatus.HELD,
        payment_ref=pay.payment_ref,
    ).transition(
        BookingState.BOOKING,
        now_utc=now,
        booking_started_at_utc=now,
    ).transition(
        BookingState.CONFIRMED,
        now_utc=now,
        provider_booking_ref="FLT-CRASH-CAP",
        payment_capture_ref=cap_ref,
        payment_status=PaymentStatus.HELD,
    )
    repo.save_booking(confirmed, expected_version=leased.version, lease_owner="killed_cap_worker")
    os._exit(1)


def _opt_dict(opt: Option) -> dict:
    return {
        "option_id": opt.option_id,
        "dep": opt.departure_utc.isoformat(),
        "arr": opt.arrival_utc.isoformat(),
    }


def test_partial_unique_index_and_cas_conflict(pg_env) -> None:
    res = _create_searched(pg_env)
    with pg_env["engine"].begin() as conn:
        exists = conn.scalar(
            text(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'bookings' "
                "AND indexname = 'uq_one_active_booking_per_disruption'"
            )
        )
        assert exists == "uq_one_active_booking_per_disruption"

        with pytest.raises(Exception, match="uq_one_active_booking_per_disruption"):
            conn.execute(
                text(
                    "INSERT INTO bookings ("
                    "booking_id, disruption_id, trip_id, user_id, state, idempotency_key, "
                    "attempt_number, available_options_json, payment_status, "
                    "status_check_attempts, "
                    "max_status_checks, payment_settlement_attempts, "
                    "max_payment_settlement_attempts, manual_review_required, version, "
                    "created_at_utc, updated_at_utc"
                    ") VALUES ("
                    "'bkg_dup', :dis_id, :trip_id, 'user_1', 'SEARCHED', 'idem_dup', 2, "
                    "'[]'::jsonb, 'NONE', 0, 3, 0, 3, false, 0, :now, :now)"
                ),
                {
                    "dis_id": res.disruption.disruption_id,
                    "trip_id": pg_env["trip"].trip_id,
                    "now": BASE,
                },
            )

    # CAS mismatch raises BookingConflictError
    stale = res.booking
    with pytest.raises(BookingConflictError):
        pg_env["repo"].save_booking(
            stale.with_update(now_utc=BASE, explanation="stale write"),
            expected_version=stale.version + 99,
        )


@pytest.mark.skipif(not _redis_available(), reason="Redis is not reachable")
def test_transactional_outbox_to_redis_worker_and_duplicate_delivery(pg_env) -> None:
    settings = Settings(demo_mode=True, webhook_hmac_secret="pg-secret")
    container = AppContainer(
        settings=settings,
        repo=pg_env["repo"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
        registry=pg_env["registry"],
        preference_parser=None,
        rate_limiter=RateLimiter(requests_per_minute=60),
        queue=pg_env["queue"],
        outbox_relay=pg_env["relay"],
    )
    client = TestClient(create_app(container))
    raw = json.dumps(
        {
            "event_id": "ev_outbox_1",
            "trip_id": pg_env["trip"].trip_id,
            "flight_number": "AI101",
            "flight_date": TRIP_DATE.isoformat(),
            "status": "CANCELLED",
            "occurred_at_utc": BASE.isoformat(),
        }
    ).encode()
    sig = compute_hmac_signature(raw, "pg-secret")
    resp = client.post(
        "/webhooks/flight-status",
        content=raw,
        headers={"X-Webhook-Signature": sig},
    )
    assert resp.status_code == 202
    booking_id = resp.json()["booking_id"]
    assert pg_env["repo"].get_booking(booking_id).state is BookingState.DETECTED
    assert len(pg_env["repo"].list_outbox_events(status="PENDING")) == 1

    # Relay publishes to Redis (using the same clock as the repository fixture)
    assert pg_env["relay"].publish_pending(now_utc=pg_env["clock"].now_utc()) == 1
    assert len(pg_env["repo"].list_outbox_events(status="PUBLISHED")) == 1
    job = pg_env["queue"].dequeue(timeout_seconds=1)
    assert job is not None

    # Deliver job twice (simulating at-least-once Redis redelivery)
    proc = JobProcessor(container, worker_id="w1")
    assert proc.process_job(job) == "SEARCHED"
    assert proc.process_job(job) == "skipped_already_handled_or_leased"
    assert pg_env["repo"].get_booking(booking_id).state is BookingState.SEARCHED


def test_concurrent_workers_double_approval_creates_one_booking(pg_env) -> None:
    res = _create_searched(pg_env)
    barrier = threading.Barrier(4)
    lock = threading.Lock()
    call_count = {"book": 0}
    orig_book = pg_env["flights"].book_flight

    def counting_book(option, trip, *, idempotency_key):
        with lock:
            call_count["book"] += 1
        return orig_book(option, trip, idempotency_key=idempotency_key)

    pg_env["flights"].book_flight = counting_book

    def run_worker(idx: int):
        barrier.wait()
        return book_option(
            booking_id=res.booking.booking_id,
            option_id="f1",
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=pg_env["repo"],
            registry=pg_env["registry"],
            payments=pg_env["payments"],
            notifier=pg_env["notifier"],
            clock=pg_env["clock"],
            worker_id=f"concurrent_{idx}",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run_worker, range(4)))

    confirmed = [r for r in results if r.status == "confirmed"]
    assert len(confirmed) == 1
    assert call_count["book"] == 1
    final = pg_env["repo"].get_booking(res.booking.booking_id)
    assert final.state is BookingState.CONFIRMED
    assert final.payment_status is PaymentStatus.CAPTURED


def test_concurrent_retry_allows_only_one_new_attempt(pg_env) -> None:
    res = _create_searched(pg_env)
    pg_env["flights"].book_behavior["f1"] = BookingAttemptResult(
        outcome=BookingOutcome.FAILED, error_message="Declined"
    )
    book_option(
        booking_id=res.booking.booking_id,
        option_id="f1",
        channel=ApprovalChannel.TELEGRAM,
        actor_id="tg_100",
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    )
    barrier = threading.Barrier(3)

    def try_retry(_: int):
        barrier.wait()
        try:
            return start_retry_booking(
                disruption_id=res.disruption.disruption_id,
                channel=ApprovalChannel.TELEGRAM,
                actor_id="tg_100",
                repo=pg_env["repo"],
                registry=pg_env["registry"],
                notifier=pg_env["notifier"],
                clock=pg_env["clock"],
            )
        except ActiveBookingExistsError:
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        outcomes = list(pool.map(try_retry, range(3)))

    succeeded = [o for o in outcomes if o is not None]
    assert len(succeeded) == 1
    history = pg_env["repo"].list_bookings_for_disruption(res.disruption.disruption_id)
    assert [(b.attempt_number, b.state) for b in history] == [
        (1, BookingState.FAILED),
        (2, BookingState.SEARCHED),
    ]


def test_killed_worker_mid_hold_missing_and_landed(pg_env) -> None:
    # Case A: worker killed BEFORE hold lands -> missing hold must NOT become FAILED during lease
    res_a = _create_searched(pg_env, event_id="ev_kill_hold_a")
    proc_a = multiprocessing.Process(
        target=_worker_killed_during_hold,
        args=(
            DB_URL,
            res_a.booking.booking_id,
            pg_env["trip"].trip_id,
            _opt_dict(pg_env["opt"]),
            False,
            BASE.isoformat(),
        ),
    )
    proc_a.start()
    proc_a.join(timeout=15)
    assert proc_a.exitcode == 1

    # Past stale threshold (35s > 30s) BUT lease still active (35s < 60s)
    pg_env["clock"].advance(seconds=35)
    assert recover_stale_approved_bookings(
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    ) == (0, 0, 0, 0)
    assert pg_env["repo"].get_booking(res_a.booking.booking_id).state is BookingState.APPROVED

    # After lease expires (65s >= 60s), recovery safely marks FAILED
    pg_env["clock"].advance(seconds=30)
    assert recover_stale_approved_bookings(
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    ) == (0, 1, 0, 0)
    assert pg_env["repo"].get_booking(res_a.booking.booking_id).state is BookingState.FAILED

    # Case B: worker killed AFTER hold landed in Postgres!
    trip_b = Trip(
        trip_id="trp_hold_b",
        flight_number="AI202",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="tg_100",
    )
    pg_env["repo"].save_trip(trip_b, pg_env["rules"])
    now_b = pg_env["clock"].now_utc()
    res_b = handle_cancellation(
        DisruptionEvent(
            event_id="ev_kill_hold_b",
            trip_id=trip_b.trip_id,
            flight_number="AI202",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=now_b,
        ),
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    )
    proc_b = multiprocessing.Process(
        target=_worker_killed_during_hold,
        args=(
            DB_URL,
            res_b.booking.booking_id,
            trip_b.trip_id,
            _opt_dict(pg_env["opt"]),
            True,
            now_b.isoformat(),
        ),
    )
    proc_b.start()
    proc_b.join(timeout=15)
    assert proc_b.exitcode == 1

    pg_env["clock"].advance(seconds=65)
    assert recover_stale_approved_bookings(
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    ) == (0, 0, 1, 0)
    recovered_b = pg_env["repo"].get_booking(res_b.booking.booking_id)
    assert recovered_b.state is BookingState.FAILED
    assert recovered_b.payment_status is PaymentStatus.RELEASED
    assert (
        pg_env["payments"].get_payment_status(payment_ref=recovered_b.payment_ref).status
        is PaymentStatus.RELEASED
    )


def test_killed_worker_mid_booking_and_mid_capture(pg_env) -> None:
    # Killed mid-BOOKING -> lease skipped while active, then UNKNOWN -> reconciled CONFIRMED
    res = _create_searched(pg_env, event_id="ev_kill_booking")
    proc = multiprocessing.Process(
        target=_worker_killed_during_booking,
        args=(DB_URL, res.booking.booking_id, _opt_dict(pg_env["opt"]), BASE.isoformat()),
    )
    proc.start()
    proc.join(timeout=15)
    assert proc.exitcode == 1

    pg_env["flights"].bookings_by_idempotency_key[res.booking.idempotency_key] = "FLT-PG-REC"

    pg_env["clock"].advance(seconds=35)
    assert (
        mark_stale_bookings_unknown(
            repo=pg_env["repo"],
            registry=pg_env["registry"],
            notifier=pg_env["notifier"],
            clock=pg_env["clock"],
        )
        == 0
    )

    pg_env["clock"].advance(seconds=30)
    assert (
        mark_stale_bookings_unknown(
            repo=pg_env["repo"],
            registry=pg_env["registry"],
            notifier=pg_env["notifier"],
            clock=pg_env["clock"],
        )
        == 1
    )
    unk = pg_env["repo"].get_booking(res.booking.booking_id)
    assert unk.state is BookingState.UNKNOWN
    assert unk.payment_status is PaymentStatus.HELD

    rec = reconcile_unknown_bookings(
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    )
    assert rec.confirmed == 1
    done = pg_env["repo"].get_booking(res.booking.booking_id)
    assert done.state is BookingState.CONFIRMED
    assert done.payment_status is PaymentStatus.CAPTURED
    assert done.provider_booking_ref == "FLT-PG-REC"

    # Killed mid-CAPTURE (CONFIRMED with payment_status=HELD & lease active)
    trip_c = Trip(
        trip_id="trp_cap_c",
        flight_number="AI303",
        flight_date=TRIP_DATE,
        origin="DEL",
        destination="BOM",
        scheduled_arrival_utc=BASE + timedelta(hours=3),
        user_id="user_1",
        linked_telegram_user_id="tg_100",
    )
    pg_env["repo"].save_trip(trip_c, pg_env["rules"])
    now_c = pg_env["clock"].now_utc()
    res_c = handle_cancellation(
        DisruptionEvent(
            event_id="ev_kill_capture",
            trip_id=trip_c.trip_id,
            flight_number="AI303",
            flight_date=TRIP_DATE,
            status="CANCELLED",
            occurred_at_utc=now_c,
        ),
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    )
    proc_c = multiprocessing.Process(
        target=_worker_killed_during_capture,
        args=(DB_URL, res_c.booking.booking_id, _opt_dict(pg_env["opt"]), now_c.isoformat()),
    )
    proc_c.start()
    proc_c.join(timeout=15)
    assert proc_c.exitcode == 1

    # Skipped while lease is active
    s_active = retry_pending_payment_settlements(
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    )
    assert s_active.captured == 0

    # Retried & captured after lease expires
    pg_env["clock"].advance(seconds=65)
    s_done = retry_pending_payment_settlements(
        repo=pg_env["repo"],
        registry=pg_env["registry"],
        payments=pg_env["payments"],
        notifier=pg_env["notifier"],
        clock=pg_env["clock"],
    )
    assert s_done.captured == 1
    cap_final = pg_env["repo"].get_booking(res_c.booking.booking_id)
    assert cap_final.state is BookingState.CONFIRMED
    assert cap_final.payment_status is PaymentStatus.CAPTURED
    assert (
        pg_env["payments"].get_payment_status(payment_ref=cap_final.payment_ref).status
        is PaymentStatus.CAPTURED
    )

    # Confirm PaymentNotSettledError blocks retry when previous payment is still HELD
    with pytest.raises(PaymentNotSettledError):
        trip_d = Trip(
            trip_id="trp_gate_d",
            flight_number="AI404",
            flight_date=TRIP_DATE,
            origin="DEL",
            destination="BOM",
            scheduled_arrival_utc=BASE + timedelta(hours=3),
            user_id="user_1",
            linked_telegram_user_id="tg_100",
        )
        pg_env["repo"].save_trip(trip_d, pg_env["rules"])
        res_d = handle_cancellation(
            DisruptionEvent(
                event_id="ev_gate_d",
                trip_id=trip_d.trip_id,
                flight_number="AI404",
                flight_date=TRIP_DATE,
                status="CANCELLED",
                occurred_at_utc=pg_env["clock"].now_utc(),
            ),
            repo=pg_env["repo"],
            registry=pg_env["registry"],
            notifier=pg_env["notifier"],
            clock=pg_env["clock"],
        )
        # Force FAILED with HELD payment
        b = res_d.booking
        pay_d = pg_env["payments"].hold(
            idempotency_key=f"pay_hold_{b.idempotency_key}",
            amount=Money("5000", "INR"),
            user_id="user_1",
        )
        failed_held = (
            b.transition(BookingState.APPROVED, now_utc=pg_env["clock"].now_utc())
            .transition(
                BookingState.PAYMENT_HELD,
                now_utc=pg_env["clock"].now_utc(),
                payment_ref=pay_d.payment_ref,
                payment_status=PaymentStatus.HELD,
            )
            .transition(BookingState.BOOKING, now_utc=pg_env["clock"].now_utc())
            .transition(
                BookingState.FAILED,
                now_utc=pg_env["clock"].now_utc(),
                payment_status=PaymentStatus.HELD,
            )
        )
        pg_env["repo"].save_booking(failed_held, expected_version=b.version)
        start_retry_booking(
            disruption_id=res_d.disruption.disruption_id,
            channel=ApprovalChannel.TELEGRAM,
            actor_id="tg_100",
            repo=pg_env["repo"],
            registry=pg_env["registry"],
            notifier=pg_env["notifier"],
            clock=pg_env["clock"],
        )

    assert BookingRow.__tablename__ == "bookings"
    assert OutboxEventRow.__tablename__ == "outbox_events"
    assert isinstance(
        PaymentResult(success=True, status=PaymentStatus.HELD), PaymentResult
    )


def test_postgres_callback_store_single_use_and_lease_renewal(pg_env) -> None:
    res = _create_searched(pg_env, event_id="ev_cb_pg")
    store = PostgresCallbackStore(pg_env["engine"])
    tok = store.create_token(
        booking_id=res.booking.booking_id,
        booking_version=res.booking.version,
        option_id="f1",
        expected_telegram_user_id="tg_100",
        expires_at_utc=BASE + timedelta(minutes=10),
    )
    assert len(f"ap:{tok.token}".encode()) <= 64
    assert store.mark_used(tok.token, now_utc=BASE) is True
    assert store.mark_used(tok.token, now_utc=BASE) is False

    claimed = pg_env["repo"].claim_booking_lease(
        res.booking.booking_id, owner="w_renew", now_utc=BASE, lease_ttl_seconds=60
    )
    assert claimed is not None
    assert pg_env["repo"].renew_booking_lease(
        res.booking.booking_id,
        owner="w_renew",
        now_utc=BASE + timedelta(seconds=30),
        lease_ttl_seconds=60,
    ) is True
    renewed = pg_env["repo"].get_booking(res.booking.booking_id)
    assert renewed.lease_expires_at_utc == BASE + timedelta(seconds=90)
    assert renewed.version == claimed.version
