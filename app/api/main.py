"""FastAPI application factory and routes with strict session isolation & field scrubbing."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware

from app.adapters.telegram import redact_telegram_token
from app.api.dependencies import AppContainer, build_default_container
from app.api.schemas import (
    BookingOut,
    CancellationResponse,
    CreateTripRequest,
    DemoApproveRequest,
    DemoApproveResponse,
    DemoCancelRequest,
    DemoTripListOut,
    FlightStatusWebhookRequest,
    OptionOut,
    TimelineEventOut,
    TimelineOut,
    TripOut,
)
from app.api.security import (
    DEMO_SESSION_COOKIE,
    DEMO_SESSION_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    new_session_id,
    verify_hmac_signature,
)
from app.domain.errors import (
    ActiveBookingExistsError,
    DemoApprovalNotAllowedError,
    PaymentNotSettledError,
    ProviderConfigError,
    ValidationError,
)
from app.domain.models import (
    ApprovalChannel,
    Booking,
    DisruptionEvent,
    Option,
    PaymentStatus,
    TravelMode,
    Trip,
    UserRules,
)
from app.domain.money import Money
from app.domain.states import RETRYABLE_TERMINAL_STATES, BookingState
from app.domain.time_utils import format_ist
from app.usecases.book_option import book_option
from app.usecases.handle_cancellation import handle_cancellation
from app.usecases.provider_registry import ALLOWED_DEMO_WEB_PROVIDERS
from app.usecases.retry_booking import start_retry_booking

_INTERNAL_TIMELINE_KEYS = frozenset({
    "idempotency_key",
    "lease_owner",
    "lease_expires_at_utc",
    "payment_hold_ref",
    "payment_capture_ref",
    "payment_release_ref",
    "payment_refund_ref",
    "payment_ref",
    "source_event_id",
    "version",
    "error",
    "detail",
})


def _is_mock_provider(provider: str) -> bool:
    return provider in ALLOWED_DEMO_WEB_PROVIDERS


def _provider_label(provider: str) -> str:
    if provider == "mock_airline":
        return "MOCK AIRLINE SERVICE — NOT A REAL BOOKING"
    if provider == "fake":
        return "MOCK/FAKE DATA — NOT A REAL BOOKING"
    return provider


def _data_source_notice(c: AppContainer) -> str:
    fp = c.settings.flight_provider
    bp = c.settings.bus_provider
    if _is_mock_provider(fp) or _is_mock_provider(bp):
        return (
            f"MOCK/SIMULATED DATA ONLY (flights={fp}, buses={bp}) — "
            "no real bookings or real payments are made."
        )
    return f"Active providers: flights={fp}, buses={bp}"


def _option_out(opt: Option, *, buffer_minutes: int) -> OptionOut:
    d2d = opt.door_to_door_arrival_utc(buffer_minutes)
    return OptionOut(
        option_id=opt.option_id,
        provider=opt.provider,
        is_mock=_is_mock_provider(opt.provider),
        provider_label=_provider_label(opt.provider),
        mode=opt.mode.value,
        carrier=opt.carrier,
        service_code=opt.service_code,
        origin=opt.origin,
        destination=opt.destination,
        departure_utc=opt.departure_utc.isoformat(),
        departure_ist=format_ist(opt.departure_utc),
        arrival_utc=opt.arrival_utc.isoformat(),
        arrival_ist=format_ist(opt.arrival_utc),
        door_to_door_arrival_utc=d2d.isoformat(),
        door_to_door_arrival_ist=format_ist(d2d),
        price_amount=str(opt.price.amount),
        price_currency=opt.price.currency,
        seats_available=opt.seats_available,
        transfers=opt.transfers,
        transfer_to_origin_minutes=opt.transfer_to_origin_minutes,
        transfer_from_dest_minutes=opt.transfer_from_dest_minutes,
    )


def _safe_status_message(b: Booking) -> str | None:
    if b.state is BookingState.UNKNOWN:
        return "Checking your booking, please don't book again."
    if b.state is BookingState.CONFIRMED:
        return "Booking confirmed (simulated payment settled)."
    if b.state is BookingState.FAILED:
        if b.payment_status is PaymentStatus.RELEASED:
            return "Booking failed. Simulated payment hold was released."
        if b.payment_status is PaymentStatus.REFUNDED:
            return "Booking failed. Simulated payment was refunded."
        if b.payment_status is PaymentStatus.NONE:
            return "Booking failed. No simulated payment was held."
        return "Booking failed. Simulated payment settlement is pending."
    if b.state is BookingState.EXPIRED:
        return "Approval expired. Nothing was booked."
    if b.state is BookingState.NO_OPTIONS:
        return "No replacement options matched your rules."
    if b.manual_review_required:
        return "Manual review required. Simulated payment remains held."
    return None


def _booking_out(b: Booking, *, buffer_minutes: int) -> BookingOut:
    can_retry = (
        b.state in RETRYABLE_TERMINAL_STATES
        and b.payment_status in {PaymentStatus.NONE, PaymentStatus.RELEASED}
    )
    return BookingOut(
        booking_id=b.booking_id,
        disruption_id=b.disruption_id,
        state=b.state.value,
        attempt_number=b.attempt_number,
        payment_status=b.payment_status.value,
        needs_review=b.manual_review_required,
        selected_option_id=b.selected_option.option_id if b.selected_option else None,
        approval_expires_at_utc=(
            b.approval_expires_at_utc.isoformat() if b.approval_expires_at_utc else None
        ),
        approval_expires_at_ist=(
            format_ist(b.approval_expires_at_utc) if b.approval_expires_at_utc else None
        ),
        provider_booking_ref=b.provider_booking_ref,
        explanation=b.explanation,
        status_message=_safe_status_message(b),
        can_retry=can_retry,
        available_options=[
            _option_out(o, buffer_minutes=buffer_minutes) for o in b.available_options
        ],
    )


def _sanitize_timeline_payload(payload: dict[str, Any], bot_token: str) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, val in payload.items():
        if key in _INTERNAL_TIMELINE_KEYS:
            continue
        if isinstance(val, str):
            clean[key] = redact_telegram_token(val, bot_token)
        else:
            clean[key] = val
    return clean


def _trip_out(trip: Trip, rules: UserRules, bookings: list[Booking], c: AppContainer) -> TripOut:
    return TripOut(
        trip_id=trip.trip_id,
        flight_number=trip.flight_number,
        flight_date=trip.flight_date.isoformat(),
        origin=trip.origin,
        destination=trip.destination,
        scheduled_arrival_utc=trip.scheduled_arrival_utc.isoformat(),
        scheduled_arrival_ist=format_ist(trip.scheduled_arrival_utc),
        is_demo=trip.is_demo,
        flight_provider=c.settings.flight_provider,
        bus_provider=c.settings.bus_provider,
        data_source_notice=_data_source_notice(c),
        rules={
            "max_price_amount": str(rules.max_price.amount),
            "max_price_currency": rules.max_price.currency,
            "latest_arrival_utc": rules.latest_arrival_utc.isoformat(),
            "latest_arrival_ist": format_ist(rules.latest_arrival_utc),
            "allowed_modes": sorted(m.value for m in rules.allowed_modes),
            "buffer_minutes": rules.buffer_minutes,
        },
        bookings=[_booking_out(b, buffer_minutes=rules.buffer_minutes) for b in bookings],
    )


def _extract_session_id(request: Request) -> str | None:
    header = request.headers.get(DEMO_SESSION_HEADER)
    if header and header.strip():
        return header.strip()
    cookie = request.cookies.get(DEMO_SESSION_COOKIE)
    if cookie and cookie.strip():
        return cookie.strip()
    return None


def _check_demo_access(trip: Trip, request: Request) -> str | None:
    if not trip.is_demo:
        return None
    visitor_session = _extract_session_id(request)
    if not trip.session_id or not visitor_session or visitor_session != trip.session_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo trip belongs to a different session",
        )
    return visitor_session


def _get_container(request: Request) -> AppContainer:
    return request.app.state.container


ContainerDep = Annotated[AppContainer, Depends(_get_container)]


def create_app(container: AppContainer | None = None) -> FastAPI:
    active_container = container or build_default_container()
    active_container.settings.validate_fail_fast()

    app = FastAPI(title="Travel Disruption Recovery Agent", version="0.4.0")
    app.state.container = active_container

    app.add_middleware(
        CORSMiddleware,
        allow_origins=active_container.settings.parsed_cors_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", DEMO_SESSION_HEADER, WEBHOOK_SIGNATURE_HEADER],
    )

    def enforce_rate_limit(
        request: Request,
        c: ContainerDep,
    ) -> None:
        client_ip = request.client.host if request.client else "unknown"
        bucket = f"{client_ip}:{request.url.path}"
        if not c.rate_limiter.allow(bucket):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
            )

    @app.get("/health")
    def health(c: ContainerDep) -> dict[str, object]:
        redis_ok = None
        if c.queue is not None:
            try:
                redis_ok = c.queue.ping()
            except Exception:
                redis_ok = False
        return {
            "status": "ok",
            "redis_ok": redis_ok,
            "demo_mode": c.settings.demo_mode,
            "flight_provider": c.settings.flight_provider,
            "bus_provider": c.settings.bus_provider,
            "mock_mode": (
                _is_mock_provider(c.settings.flight_provider)
                or _is_mock_provider(c.settings.bus_provider)
            ),
            "telegram_enabled": bool(c.telegram_poller and c.telegram_poller.enabled),
            "aeroapi_enabled": bool(c.aeroapi and c.aeroapi.enabled),
        }

    @app.post(
        "/trips",
        response_model=TripOut,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def create_trip(
        payload: CreateTripRequest,
        request: Request,
        response: Response,
        c: ContainerDep,
    ) -> TripOut:
        if payload.is_demo and not c.settings.demo_mode:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo trips are disabled outside demo mode",
            )
        session_id: str | None = None
        if payload.is_demo:
            session_id = _extract_session_id(request) or new_session_id()
            response.set_cookie(
                key=DEMO_SESSION_COOKIE,
                value=session_id,
                httponly=True,
                samesite="lax",
                secure=c.settings.app_env.strip().lower() == "production",
            )

        trip_id = f"trp_{uuid4().hex[:12]}"
        try:
            trip = Trip(
                trip_id=trip_id,
                flight_number=payload.flight_number,
                flight_date=payload.flight_date,
                origin=payload.origin,
                destination=payload.destination,
                scheduled_arrival_utc=payload.scheduled_arrival_utc,
                user_id=payload.user_id,
                passenger_name=payload.passenger_name,
                linked_telegram_user_id=payload.linked_telegram_user_id,
                is_demo=payload.is_demo,
                session_id=session_id,
            )
            rules = UserRules(
                max_price=Money(payload.rules.max_price_amount, payload.rules.max_price_currency),
                latest_arrival_utc=payload.rules.latest_arrival_utc,
                allowed_modes=frozenset(TravelMode(m) for m in payload.rules.allowed_modes),
                buffer_minutes=payload.rules.buffer_minutes,
            )
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        c.repo.save_trip(trip, rules)
        return _trip_out(trip, rules, [], c)

    @app.get(
        "/trips/{trip_id}",
        response_model=TripOut,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def get_trip(
        trip_id: str,
        request: Request,
        c: ContainerDep,
    ) -> TripOut:
        trip = c.repo.get_trip(trip_id)
        rules = c.repo.get_user_rules(trip_id)
        if trip is None or rules is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
        _check_demo_access(trip, request)
        bookings = c.repo.list_bookings_for_trip(trip_id)
        return _trip_out(trip, rules, bookings, c)

    @app.get(
        "/trips/{trip_id}/timeline",
        response_model=TimelineOut,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def get_timeline(
        trip_id: str,
        request: Request,
        c: ContainerDep,
    ) -> TimelineOut:
        trip = c.repo.get_trip(trip_id)
        if trip is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
        _check_demo_access(trip, request)
        events = c.repo.list_timeline(trip_id)
        return TimelineOut(
            trip_id=trip_id,
            events=[
                TimelineEventOut(
                    event_id=ev.event_id,
                    disruption_id=ev.disruption_id,
                    booking_id=ev.booking_id,
                    event_type=ev.event_type,
                    from_state=ev.from_state.value if ev.from_state else None,
                    to_state=ev.to_state.value if ev.to_state else None,
                    actor=ev.actor,
                    occurred_at_utc=ev.occurred_at_utc.isoformat(),
                    occurred_at_ist=format_ist(ev.occurred_at_utc),
                    details=_sanitize_timeline_payload(
                        ev.payload, c.settings.telegram_bot_token
                    ),
                )
                for ev in events
            ],
        )

    @app.post(
        "/webhooks/flight-status",
        response_model=CancellationResponse,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(enforce_rate_limit)],
    )
    async def flight_status_webhook(
        request: Request,
        c: ContainerDep,
    ) -> CancellationResponse:
        raw_body = await request.body()
        sig = request.headers.get(WEBHOOK_SIGNATURE_HEADER)
        if not verify_hmac_signature(raw_body, sig, c.settings.webhook_hmac_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature",
            )
        try:
            payload = FlightStatusWebhookRequest.model_validate_json(raw_body)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid payload: {exc}") from exc

        event = DisruptionEvent(
            event_id=payload.event_id,
            trip_id=payload.trip_id,
            flight_number=payload.flight_number,
            flight_date=payload.flight_date,
            status=payload.status,
            occurred_at_utc=payload.occurred_at_utc,
            reason=payload.reason,
        )
        try:
            result = handle_cancellation(
                event,
                repo=c.repo,
                registry=c.registry,
                notifier=c.notifier,
                clock=c.clock,
                preference_parser=c.preference_parser,
                auto_search=False,
                actor="webhook:flight_status",
            )
        except ValidationError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

        return CancellationResponse(
            status=result.status,
            disruption_id=result.disruption.disruption_id if result.disruption else None,
            booking_id=result.booking.booking_id if result.booking else None,
            booking_state=result.booking.state.value if result.booking else None,
        )

    @app.get(
        "/demo/trips",
        response_model=DemoTripListOut,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def list_demo_trips(request: Request, c: ContainerDep) -> DemoTripListOut:
        if not c.settings.demo_mode:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo endpoints are disabled",
            )
        session_id = _extract_session_id(request)
        trips_out: list[TripOut] = []
        if session_id:
            for trip in c.repo.list_demo_trips_for_session(session_id):
                rules = c.repo.get_user_rules(trip.trip_id)
                if rules is None:
                    continue
                bookings = c.repo.list_bookings_for_trip(trip.trip_id)
                trips_out.append(_trip_out(trip, rules, bookings, c))
        return DemoTripListOut(
            demo_mode=c.settings.demo_mode,
            web_approval_allowed=(
                c.settings.demo_mode
                and c.settings.flight_provider in ALLOWED_DEMO_WEB_PROVIDERS
                and c.settings.bus_provider in ALLOWED_DEMO_WEB_PROVIDERS
            ),
            flight_provider=c.settings.flight_provider,
            bus_provider=c.settings.bus_provider,
            data_source_notice=_data_source_notice(c),
            trips=trips_out,
        )

    @app.post(
        "/demo/trips/{trip_id}/cancel",
        response_model=CancellationResponse,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def demo_cancel_trip(
        trip_id: str,
        payload: DemoCancelRequest,
        request: Request,
        c: ContainerDep,
    ) -> CancellationResponse:
        if not c.settings.demo_mode:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo endpoints are disabled",
            )
        trip = c.repo.get_trip(trip_id)
        if trip is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
        if not trip.is_demo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only demo trips may use this endpoint",
            )
        _check_demo_access(trip, request)

        event = DisruptionEvent(
            event_id=f"demo_cancel_{trip.trip_id}_{trip.flight_number}_{trip.flight_date.isoformat()}",
            trip_id=trip.trip_id,
            flight_number=trip.flight_number,
            flight_date=trip.flight_date,
            status="CANCELLED",
            occurred_at_utc=c.clock.now_utc(),
            reason=payload.reason,
        )
        result = handle_cancellation(
            event,
            repo=c.repo,
            registry=c.registry,
            notifier=c.notifier,
            clock=c.clock,
            preference_parser=c.preference_parser,
            auto_search=False,
            actor="demo:cancel_button",
        )
        return CancellationResponse(
            status=result.status,
            disruption_id=result.disruption.disruption_id if result.disruption else None,
            booking_id=result.booking.booking_id if result.booking else None,
            booking_state=result.booking.state.value if result.booking else None,
        )

    @app.post(
        "/demo/trips/{trip_id}/bookings/{booking_id}/approve",
        response_model=DemoApproveResponse,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def demo_approve_booking(
        trip_id: str,
        booking_id: str,
        payload: DemoApproveRequest,
        request: Request,
        c: ContainerDep,
    ) -> DemoApproveResponse:
        if not c.settings.demo_mode:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo web approval is disabled outside demo mode",
            )
        trip = c.repo.get_trip(trip_id)
        if trip is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
        if not trip.is_demo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only demo trips may use web approval",
            )
        visitor_session = _check_demo_access(trip, request)
        booking = c.repo.get_booking(booking_id)
        if booking is None or booking.trip_id != trip_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

        try:
            res = book_option(
                booking_id=booking_id,
                option_id=payload.option_id,
                channel=ApprovalChannel.DEMO_WEB,
                actor_id="demo:visitor",
                session_id=visitor_session,
                repo=c.repo,
                registry=c.registry,
                payments=c.payments,
                notifier=c.notifier,
                clock=c.clock,
                preference_parser=c.preference_parser,
            )
        except (DemoApprovalNotAllowedError, ProviderConfigError) as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
            ) from exc

        msg = _safe_status_message(res.booking) or {
            "already_processed": "Already processed.",
            "conflict": "Another option is already active or confirmed.",
            "price_changed": "Price changed on re-check. Please review and approve again.",
            "option_unavailable": "Selected option is gone. Please choose an updated option.",
            "pending_recovery": "Checking payment status, please don't book again.",
        }.get(res.status, f"Booking status: {res.booking.state.value}")

        return DemoApproveResponse(
            status=res.status,
            booking_id=res.booking.booking_id,
            booking_state=res.booking.state.value,
            payment_status=res.booking.payment_status.value,
            provider_booking_ref=res.booking.provider_booking_ref,
            message=msg,
        )

    @app.post(
        "/demo/trips/{trip_id}/disruptions/{disruption_id}/retry",
        response_model=CancellationResponse,
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(enforce_rate_limit)],
    )
    def demo_retry_disruption(
        trip_id: str,
        disruption_id: str,
        request: Request,
        c: ContainerDep,
    ) -> CancellationResponse:
        if not c.settings.demo_mode:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo endpoints are disabled",
            )
        trip = c.repo.get_trip(trip_id)
        if trip is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Trip not found")
        if not trip.is_demo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only demo trips may use this endpoint",
            )
        visitor_session = _check_demo_access(trip, request)
        disruption = c.repo.get_disruption(disruption_id)
        if disruption is None or disruption.trip_id != trip_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Disruption not found"
            )

        try:
            res = start_retry_booking(
                disruption_id=disruption_id,
                channel=ApprovalChannel.DEMO_WEB,
                actor_id="demo:visitor",
                session_id=visitor_session,
                repo=c.repo,
                registry=c.registry,
                notifier=c.notifier,
                clock=c.clock,
                preference_parser=c.preference_parser,
                auto_search=False,
            )
        except DemoApprovalNotAllowedError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
        except (ActiveBookingExistsError, PaymentNotSettledError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

        return CancellationResponse(
            status="retry_queued",
            disruption_id=disruption_id,
            booking_id=res.booking.booking_id,
            booking_state=res.booking.state.value,
        )

    return app


app = create_app()
