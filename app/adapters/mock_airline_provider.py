"""HTTP adapter for the standalone mock airline service behind FlightProviderPort."""

from __future__ import annotations

from datetime import datetime

import httpx

from app.domain.models import Option, TravelMode, Trip
from app.domain.money import Money
from app.ports.results import (
    BookingAttemptResult,
    BookingLookupResult,
    BookingOutcome,
    LookupStatus,
    OfferRecheckResult,
)


def _to_option(data: dict) -> Option:
    return Option(
        option_id=data["offer_id"],
        provider="mock_airline",
        mode=TravelMode.FLIGHT,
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


class MockAirlineProvider:
    """Talks to the separate mock_airline HTTP service (MOCK ONLY — no real bookings)."""

    provider_name = "mock_airline"

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 130.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._client = httpx.Client(
            base_url=self._base_url,
            timeout=timeout_seconds,
            trust_env=False,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def search_flights(self, trip: Trip) -> list[Option]:
        resp = self._client.post(
            "/v1/offers/search",
            json={
                "origin": trip.origin,
                "destination": trip.destination,
                "departure_date": trip.flight_date.isoformat(),
            },
        )
        resp.raise_for_status()
        body = resp.json()
        return [_to_option(item) for item in body.get("offers", [])]

    def recheck_offer(self, option: Option, trip: Trip) -> OfferRecheckResult:
        resp = self._client.get(f"/v1/offers/{option.option_id}")
        resp.raise_for_status()
        body = resp.json()
        if not body.get("available"):
            return OfferRecheckResult(
                available=False,
                reason=body.get("reason") or "Mock offer unavailable",
            )
        return OfferRecheckResult(available=True, option=_to_option(body["offer"]))

    def book_flight(
        self,
        option: Option,
        trip: Trip,
        *,
        idempotency_key: str,
    ) -> BookingAttemptResult:
        # Never retry POST /v1/orders on timeout or ambiguous error.
        try:
            resp = self._client.post(
                "/v1/orders",
                json={
                    "offer_id": option.option_id,
                    "idempotency_key": idempotency_key,
                    "passenger_name": trip.passenger_name,
                    "trip_id": trip.trip_id,
                },
            )
        except httpx.TimeoutException as exc:
            return BookingAttemptResult(
                outcome=BookingOutcome.UNKNOWN,
                error_message=f"Mock airline timeout: {exc}",
            )
        except httpx.TransportError as exc:
            return BookingAttemptResult(
                outcome=BookingOutcome.UNKNOWN,
                error_message=f"Mock airline transport error: {exc}",
            )

        if resp.status_code in {200, 201}:
            body = resp.json()
            if body.get("status") == "confirmed" and body.get("pnr"):
                return BookingAttemptResult(
                    outcome=BookingOutcome.CONFIRMED,
                    provider_booking_ref=str(body["pnr"]),
                )
            return BookingAttemptResult(
                outcome=BookingOutcome.UNKNOWN,
                error_message=f"Unexpected confirmation payload: {body}",
            )

        if resp.status_code in {400, 404, 409, 422}:
            try:
                detail = resp.json().get("detail", {})
                err = detail.get("error") if isinstance(detail, dict) else str(detail)
            except Exception:
                err = resp.text
            return BookingAttemptResult(
                outcome=BookingOutcome.FAILED,
                error_message=str(err or f"HTTP {resp.status_code} rejection"),
            )

        # 5xx / 504 / ambiguous status must be reconciled as UNKNOWN.
        return BookingAttemptResult(
            outcome=BookingOutcome.UNKNOWN,
            error_message=f"Mock airline ambiguous HTTP {resp.status_code}",
        )

    def get_booking_status(
        self,
        *,
        idempotency_key: str,
        provider_booking_ref: str | None = None,
    ) -> BookingLookupResult:
        try:
            resp = self._client.get(
                "/v1/orders/lookup",
                params={"idempotency_key": idempotency_key},
            )
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:
            return BookingLookupResult(
                status=LookupStatus.STILL_UNKNOWN,
                detail=f"Lookup error: {exc}",
            )

        status_str = str(body.get("status", "")).lower()
        if status_str == "confirmed" and body.get("pnr"):
            return BookingLookupResult(
                status=LookupStatus.CONFIRMED,
                provider_booking_ref=str(body["pnr"]),
                detail=body.get("detail"),
            )
        if status_str in {"failed", "not_found_definitive"}:
            return BookingLookupResult(
                status=LookupStatus.FAILED,
                detail=body.get("detail") or "Mock airline confirmed no booking exists",
            )
        return BookingLookupResult(
            status=LookupStatus.STILL_UNKNOWN,
            detail=body.get("detail") or "Order still pending at mock airline",
        )
