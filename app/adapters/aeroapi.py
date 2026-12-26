"""Optional FlightAware AeroAPI v4 polling adapter (disabled cleanly without an API key)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import httpx

from app.domain.models import DisruptionEvent, Trip


class AeroAPIFlightStatus:
    """Polls AeroAPI v4 GET /flights/{ident} using x-apikey. Disabled if api_key is empty."""

    provider_name = "aeroapi"

    def __init__(
        self,
        *,
        api_key: str = "",
        base_url: str = "https://aeroapi.flightaware.com/aeroapi",
        timeout_seconds: float = 15.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._base_url = base_url.rstrip("/")
        self._client = (
            httpx.Client(
                base_url=self._base_url,
                timeout=timeout_seconds,
                headers={"x-apikey": self._api_key},
                trust_env=False,
                transport=transport,
            )
            if self._api_key
            else None
        )

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def check_status(self, trip: Trip) -> DisruptionEvent | None:
        if self._client is None:
            return None
        resp = self._client.get(f"/flights/{trip.flight_number}")
        resp.raise_for_status()
        body = resp.json()
        for flt in body.get("flights", []):
            sched_out = flt.get("scheduled_out") or flt.get("scheduled_off")
            if sched_out:
                try:
                    sched_date = datetime.fromisoformat(sched_out.replace("Z", "+00:00")).date()
                    if sched_date != trip.flight_date:
                        continue
                except ValueError:
                    pass
            status_text = str(flt.get("status") or "").lower()
            is_cancelled = bool(flt.get("cancelled")) or (
                "cancelled" in status_text or "canceled" in status_text
            )
            if is_cancelled:
                fa_id = str(flt.get("fa_flight_id") or f"{trip.flight_number}_{trip.flight_date}")
                return DisruptionEvent(
                    event_id=f"aeroapi_{fa_id}_cancelled",
                    trip_id=trip.trip_id,
                    flight_number=trip.flight_number,
                    flight_date=trip.flight_date,
                    status="CANCELLED",
                    occurred_at_utc=datetime.now(UTC),
                    reason=str(flt.get("status") or "Cancelled per AeroAPI"),
                )
        return None

    def poll_cancellations(self, trips: Sequence[Trip]) -> list[DisruptionEvent]:
        if self._client is None:
            return []
        found: list[DisruptionEvent] = []
        for trip in trips:
            ev = self.check_status(trip)
            if ev is not None:
                found.append(ev)
        return found
