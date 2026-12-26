"""Opaque Telegram callback token port (fits Telegram's 64-byte callback_data limit)."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True, slots=True)
class CallbackToken:
    token: str
    booking_id: str
    booking_version: int
    option_id: str
    expected_telegram_user_id: str
    expires_at_utc: datetime
    used_at_utc: datetime | None = None


class CallbackStorePort(Protocol):
    def create_token(
        self,
        *,
        booking_id: str,
        booking_version: int,
        option_id: str,
        expected_telegram_user_id: str,
        expires_at_utc: datetime,
    ) -> CallbackToken: ...

    def get_token(self, token: str) -> CallbackToken | None: ...

    def mark_used(self, token: str, *, now_utc: datetime) -> bool: ...
