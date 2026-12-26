"""In-memory and Postgres stores for opaque single-use Telegram callback tokens."""

from __future__ import annotations

import secrets
import threading
from dataclasses import replace
from datetime import UTC, datetime

from sqlalchemy import Engine, update
from sqlalchemy.orm import sessionmaker

from app.adapters.db_models import TelegramCallbackRow
from app.domain.time_utils import ensure_utc
from app.ports.callback_store import CallbackToken


class InMemoryCallbackStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tokens: dict[str, CallbackToken] = {}

    def create_token(
        self,
        *,
        booking_id: str,
        booking_version: int,
        option_id: str,
        expected_telegram_user_id: str,
        expires_at_utc: datetime,
    ) -> CallbackToken:
        token_str = secrets.token_urlsafe(12)  # 16 chars -> "ap:<16>" = 19 bytes (<= 64 bytes)
        tok = CallbackToken(
            token=token_str,
            booking_id=booking_id,
            booking_version=booking_version,
            option_id=option_id,
            expected_telegram_user_id=expected_telegram_user_id,
            expires_at_utc=ensure_utc(expires_at_utc),
        )
        with self._lock:
            self._tokens[token_str] = tok
        return tok

    def get_token(self, token: str) -> CallbackToken | None:
        with self._lock:
            return self._tokens.get(token)

    def mark_used(self, token: str, *, now_utc: datetime) -> bool:
        now = ensure_utc(now_utc)
        with self._lock:
            tok = self._tokens.get(token)
            if tok is None or tok.used_at_utc is not None:
                return False
            self._tokens[token] = replace(tok, used_at_utc=now)
            return True


class PostgresCallbackStore:
    def __init__(self, engine: Engine) -> None:
        self._session_factory = sessionmaker(engine, expire_on_commit=False)

    def create_token(
        self,
        *,
        booking_id: str,
        booking_version: int,
        option_id: str,
        expected_telegram_user_id: str,
        expires_at_utc: datetime,
    ) -> CallbackToken:
        token_str = secrets.token_urlsafe(12)
        expires = ensure_utc(expires_at_utc)
        now = datetime.now(UTC)
        with self._session_factory() as session, session.begin():
            session.add(
                TelegramCallbackRow(
                    token=token_str,
                    booking_id=booking_id,
                    booking_version=booking_version,
                    option_id=option_id,
                    expected_telegram_user_id=expected_telegram_user_id,
                    expires_at_utc=expires,
                    used_at_utc=None,
                    created_at_utc=now,
                )
            )
        return CallbackToken(
            token=token_str,
            booking_id=booking_id,
            booking_version=booking_version,
            option_id=option_id,
            expected_telegram_user_id=expected_telegram_user_id,
            expires_at_utc=expires,
        )

    def get_token(self, token: str) -> CallbackToken | None:
        with self._session_factory() as session:
            row = session.get(TelegramCallbackRow, token)
            if row is None:
                return None
            return CallbackToken(
                token=row.token,
                booking_id=row.booking_id,
                booking_version=row.booking_version,
                option_id=row.option_id,
                expected_telegram_user_id=row.expected_telegram_user_id,
                expires_at_utc=row.expires_at_utc,
                used_at_utc=row.used_at_utc,
            )

    def mark_used(self, token: str, *, now_utc: datetime) -> bool:
        now = ensure_utc(now_utc)
        stmt = (
            update(TelegramCallbackRow)
            .where(
                TelegramCallbackRow.token == token,
                TelegramCallbackRow.used_at_utc.is_(None),
            )
            .values(used_at_utc=now)
        )
        with self._session_factory() as session, session.begin():
            res = session.execute(stmt)
            return res.rowcount == 1
