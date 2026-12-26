"""Stage 1 in-memory fake adapters for testing and local development."""

from app.adapters.fake_bus_provider import FakeBusProvider
from app.adapters.fake_clock import FakeClock
from app.adapters.fake_flight_provider import FakeFlightProvider
from app.adapters.fake_flight_status import FakeFlightStatus
from app.adapters.fake_notifier import FakeNotifier, NotificationRecord
from app.adapters.fake_payments import FakePayments
from app.adapters.fake_preference_parser import FakePreferenceParser
from app.adapters.fake_repository import InMemoryRepository

__all__ = [
    "FakeBusProvider",
    "FakeClock",
    "FakeFlightProvider",
    "FakeFlightStatus",
    "FakeNotifier",
    "FakePayments",
    "FakePreferenceParser",
    "InMemoryRepository",
    "NotificationRecord",
]
