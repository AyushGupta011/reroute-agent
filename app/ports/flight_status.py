"""Flight status provider port."""

from collections.abc import Sequence
from typing import Protocol

from app.domain.models import DisruptionEvent, Trip


class FlightStatusPort(Protocol):
    provider_name: str

    def check_status(self, trip: Trip) -> DisruptionEvent | None: ...

    def poll_cancellations(self, trips: Sequence[Trip]) -> list[DisruptionEvent]: ...
