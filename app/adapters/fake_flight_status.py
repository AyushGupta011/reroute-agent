"""Fake flight status adapter."""

from collections.abc import Iterable, Sequence

from app.domain.models import DisruptionEvent, Trip


class FakeFlightStatus:
    provider_name = "fake"

    def __init__(self, events: Iterable[DisruptionEvent] = ()) -> None:
        self._events: list[DisruptionEvent] = list(events)

    def push_event(self, event: DisruptionEvent) -> None:
        self._events.append(event)

    def check_status(self, trip: Trip) -> DisruptionEvent | None:
        for event in self._events:
            if (
                event.trip_id == trip.trip_id
                and event.flight_number == trip.flight_number
                and event.flight_date == trip.flight_date
            ):
                return event
        return None

    def poll_cancellations(self, trips: Sequence[Trip]) -> list[DisruptionEvent]:
        found: list[DisruptionEvent] = []
        for trip in trips:
            ev = self.check_status(trip)
            if ev is not None and ev.status == "CANCELLED":
                found.append(ev)
        return found
