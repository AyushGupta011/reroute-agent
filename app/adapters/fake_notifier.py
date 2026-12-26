"""In-memory notifier recorder for unit and workflow tests."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.domain.models import Booking, Option, Trip
from app.domain.money import Money
from app.domain.ranking import RankedOption


@dataclass(frozen=True, slots=True)
class NotificationRecord:
    kind: str
    trip_id: str
    booking_id: str
    details: dict[str, Any] = field(default_factory=dict)


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[NotificationRecord] = []

    def send_options(
        self,
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
        explanation: str,
    ) -> None:
        self.messages.append(
            NotificationRecord(
                kind="options",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={
                    "option_ids": [r.option.option_id for r in ranked_options],
                    "explanation": explanation,
                },
            )
        )

    def send_no_options(self, trip: Trip, booking: Booking, reason: str) -> None:
        self.messages.append(
            NotificationRecord(
                kind="no_options",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={"reason": reason},
            )
        )

    def send_price_change(
        self,
        trip: Trip,
        booking: Booking,
        old_price: Money,
        new_price: Money,
        ranked_options: Sequence[RankedOption],
    ) -> None:
        self.messages.append(
            NotificationRecord(
                kind="price_change",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={
                    "old_price": str(old_price),
                    "new_price": str(new_price),
                    "option_ids": [r.option.option_id for r in ranked_options],
                },
            )
        )

    def send_option_unavailable(
        self,
        trip: Trip,
        booking: Booking,
        gone_option: Option,
        ranked_options: Sequence[RankedOption],
    ) -> None:
        self.messages.append(
            NotificationRecord(
                kind="option_unavailable",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={
                    "gone_option_id": gone_option.option_id,
                    "option_ids": [r.option.option_id for r in ranked_options],
                },
            )
        )

    def send_expired(self, trip: Trip, booking: Booking) -> None:
        self.messages.append(
            NotificationRecord(
                kind="expired",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
            )
        )

    def send_booking_confirmed(self, trip: Trip, booking: Booking) -> None:
        self.messages.append(
            NotificationRecord(
                kind="confirmed",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={"provider_booking_ref": booking.provider_booking_ref},
            )
        )

    def send_booking_failed(self, trip: Trip, booking: Booking, reason: str) -> None:
        self.messages.append(
            NotificationRecord(
                kind="failed",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={"reason": reason, "payment_status": booking.payment_status.value},
            )
        )

    def send_booking_unknown(self, trip: Trip, booking: Booking) -> None:
        self.messages.append(
            NotificationRecord(
                kind="unknown",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={"payment_status": booking.payment_status.value},
            )
        )

    def send_manual_review_required(self, trip: Trip, booking: Booking) -> None:
        self.messages.append(
            NotificationRecord(
                kind="manual_review_required",
                trip_id=trip.trip_id,
                booking_id=booking.booking_id,
                details={
                    "attempts": booking.status_check_attempts,
                    "payment_status": booking.payment_status.value,
                },
            )
        )
