"""User notification port (e.g., Telegram or fake recorder)."""

from collections.abc import Sequence
from typing import Protocol

from app.domain.models import Booking, Option, Trip
from app.domain.money import Money
from app.domain.ranking import RankedOption


class NotifierPort(Protocol):
    def send_options(
        self,
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
        explanation: str,
    ) -> None: ...

    def send_no_options(self, trip: Trip, booking: Booking, reason: str) -> None: ...

    def send_price_change(
        self,
        trip: Trip,
        booking: Booking,
        old_price: Money,
        new_price: Money,
        ranked_options: Sequence[RankedOption],
    ) -> None: ...

    def send_option_unavailable(
        self,
        trip: Trip,
        booking: Booking,
        gone_option: Option,
        ranked_options: Sequence[RankedOption],
    ) -> None: ...

    def send_expired(self, trip: Trip, booking: Booking) -> None: ...

    def send_booking_confirmed(self, trip: Trip, booking: Booking) -> None: ...

    def send_booking_failed(self, trip: Trip, booking: Booking, reason: str) -> None: ...

    def send_booking_unknown(self, trip: Trip, booking: Booking) -> None: ...

    def send_manual_review_required(self, trip: Trip, booking: Booking) -> None: ...
