"""Bus search, re-check, booking, and reconciliation port (mock data only)."""

from typing import Protocol

from app.domain.models import Option, Trip
from app.ports.results import BookingAttemptResult, BookingLookupResult, OfferRecheckResult


class BusProviderPort(Protocol):
    provider_name: str

    def search_buses(self, trip: Trip) -> list[Option]: ...

    def recheck_offer(self, option: Option, trip: Trip) -> OfferRecheckResult: ...

    def book_bus(
        self,
        option: Option,
        trip: Trip,
        *,
        idempotency_key: str,
    ) -> BookingAttemptResult: ...

    def get_booking_status(
        self,
        *,
        idempotency_key: str,
        provider_booking_ref: str | None = None,
    ) -> BookingLookupResult: ...
