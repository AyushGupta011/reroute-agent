"""Fake flight provider with scriptable re-checks, booking outcomes, and lookups."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from uuid import uuid4

from app.domain.models import Option, Trip
from app.ports.results import (
    BookingAttemptResult,
    BookingLookupResult,
    BookingOutcome,
    LookupStatus,
    OfferRecheckResult,
)


class FakeFlightProvider:
    def __init__(
        self,
        offers: Iterable[Option] = (),
        *,
        provider_name: str = "fake",
    ) -> None:
        self.provider_name = provider_name
        self.offers: dict[str, Option] = {opt.option_id: opt for opt in offers}
        self.recheck_overrides: dict[str, OfferRecheckResult] = {}
        self.book_behavior: dict[str, BookingAttemptResult | Exception] = {}
        self.lookup_scripts: dict[str, list[BookingLookupResult]] = {}
        self.default_lookup: BookingLookupResult | None = None
        self.bookings_by_idempotency_key: dict[str, str] = {}
        self.book_calls: list[tuple[str, str]] = []  # (option_id, idempotency_key)
        self.lookup_calls: list[tuple[str, str | None]] = []
        self.before_book_hook: Callable[[Option, str], None] | None = None

    def add_offer(self, option: Option) -> None:
        self.offers[option.option_id] = option

    def search_flights(self, trip: Trip) -> list[Option]:
        return [
            opt
            for opt in self.offers.values()
            if opt.origin == trip.origin and opt.destination == trip.destination
        ]

    def recheck_offer(self, option: Option, trip: Trip) -> OfferRecheckResult:
        if option.option_id in self.recheck_overrides:
            override = self.recheck_overrides[option.option_id]
            if override.available and override.option is not None:
                self.offers[override.option.option_id] = override.option
            return override
        current = self.offers.get(option.option_id)
        if current is None or current.seats_available <= 0:
            return OfferRecheckResult(available=False, reason="Offer no longer available")
        return OfferRecheckResult(available=True, option=current)

    def book_flight(
        self,
        option: Option,
        trip: Trip,
        *,
        idempotency_key: str,
    ) -> BookingAttemptResult:
        self.book_calls.append((option.option_id, idempotency_key))
        if self.before_book_hook is not None:
            self.before_book_hook(option, idempotency_key)

        if idempotency_key in self.bookings_by_idempotency_key:
            return BookingAttemptResult(
                outcome=BookingOutcome.CONFIRMED,
                provider_booking_ref=self.bookings_by_idempotency_key[idempotency_key],
            )

        scripted = self.book_behavior.get(option.option_id)
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is not None:
            if scripted.outcome is BookingOutcome.CONFIRMED and scripted.provider_booking_ref:
                self.bookings_by_idempotency_key[idempotency_key] = scripted.provider_booking_ref
            return scripted

        ref = f"FLT-{uuid4().hex[:8].upper()}"
        self.bookings_by_idempotency_key[idempotency_key] = ref
        return BookingAttemptResult(outcome=BookingOutcome.CONFIRMED, provider_booking_ref=ref)

    def get_booking_status(
        self,
        *,
        idempotency_key: str,
        provider_booking_ref: str | None = None,
    ) -> BookingLookupResult:
        self.lookup_calls.append((idempotency_key, provider_booking_ref))
        script = self.lookup_scripts.get(idempotency_key)
        if script:
            if len(script) > 1:
                return script.pop(0)
            return script[0]
        if self.default_lookup is not None:
            return self.default_lookup
        existing_ref = self.bookings_by_idempotency_key.get(idempotency_key)
        if existing_ref is not None:
            return BookingLookupResult(
                status=LookupStatus.CONFIRMED,
                provider_booking_ref=existing_ref,
                detail="Found existing booking by idempotency key",
            )
        return BookingLookupResult(
            status=LookupStatus.STILL_UNKNOWN,
            detail="Booking status not yet confirmed by provider",
        )
