"""Deterministic controllable UTC clock for tests and simulations."""

from datetime import datetime, timedelta

from app.domain.time_utils import ensure_utc


class FakeClock:
    def __init__(self, initial_utc: datetime) -> None:
        self._now = ensure_utc(initial_utc)

    def now_utc(self) -> datetime:
        return self._now

    def advance(self, *, seconds: float = 0, minutes: float = 0) -> datetime:
        self._now = self._now + timedelta(seconds=seconds, minutes=minutes)
        return self._now

    def set(self, new_utc: datetime) -> None:
        self._now = ensure_utc(new_utc)
