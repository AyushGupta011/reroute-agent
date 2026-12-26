"""Port interfaces (Clean Architecture boundaries). Depend only on app.domain."""

from app.ports.bus_provider import BusProviderPort
from app.ports.callback_store import CallbackStorePort, CallbackToken
from app.ports.clock import ClockPort
from app.ports.flight_provider import FlightProviderPort
from app.ports.flight_status import FlightStatusPort
from app.ports.notifier import NotifierPort
from app.ports.payments import PaymentsPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.ports.results import (
    BookingAttemptResult,
    BookingLookupResult,
    BookingOutcome,
    LookupStatus,
    OfferRecheckResult,
    PaymentResult,
)

__all__ = [
    "BookingAttemptResult",
    "BookingLookupResult",
    "BookingOutcome",
    "BusProviderPort",
    "CallbackStorePort",
    "CallbackToken",
    "ClockPort",
    "FlightProviderPort",
    "FlightStatusPort",
    "LookupStatus",
    "NotifierPort",
    "OfferRecheckResult",
    "PaymentResult",
    "PaymentsPort",
    "PreferenceParserPort",
    "RepositoryPort",
]
