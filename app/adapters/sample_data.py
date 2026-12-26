"""Synthetic mock flight and bus catalog for local development and demo mode."""

from datetime import UTC, datetime, timedelta

from app.domain.models import Option, TravelMode
from app.domain.money import Money


def build_default_mock_flights(base_utc: datetime | None = None) -> list[Option]:
    now = base_utc or datetime.now(UTC)
    return [
        Option(
            option_id="flt_6e_204",
            provider="fake",
            mode=TravelMode.FLIGHT,
            carrier="IndiGo (mock)",
            service_code="6E-204",
            origin="DEL",
            destination="BOM",
            departure_utc=now + timedelta(hours=2),
            arrival_utc=now + timedelta(hours=4, minutes=10),
            price=Money("5400.00", "INR"),
            seats_available=4,
            transfers=0,
            transfer_to_origin_minutes=30,
            transfer_from_dest_minutes=20,
        ),
        Option(
            option_id="flt_uk_955",
            provider="fake",
            mode=TravelMode.FLIGHT,
            carrier="Air India (mock)",
            service_code="AI-955",
            origin="DEL",
            destination="BOM",
            departure_utc=now + timedelta(hours=3),
            arrival_utc=now + timedelta(hours=5, minutes=15),
            price=Money("6100.00", "INR"),
            seats_available=2,
            transfers=0,
            transfer_to_origin_minutes=30,
            transfer_from_dest_minutes=20,
        ),
    ]


def build_default_mock_buses(base_utc: datetime | None = None) -> list[Option]:
    now = base_utc or datetime.now(UTC)
    return [
        Option(
            option_id="bus_vrl_11",
            provider="fake",
            mode=TravelMode.BUS,
            carrier="VRL Sleeper (mock)",
            service_code="VRL-11",
            origin="DEL",
            destination="BOM",
            departure_utc=now + timedelta(hours=2, minutes=30),
            arrival_utc=now + timedelta(hours=18),
            price=Money("2200.00", "INR"),
            seats_available=6,
            transfers=0,
            transfer_to_origin_minutes=20,
            transfer_from_dest_minutes=15,
        ),
    ]
