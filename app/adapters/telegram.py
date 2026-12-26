"""Telegram Bot API notifier and long-polling approval callback handler.

Uses opaque single-use tokens stored server-side (<= 64 bytes callback_data limit).
Full TLS verification is always enabled.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

from app.domain.errors import UnauthorizedApprovalError
from app.domain.models import ApprovalChannel, Booking, Option, Trip
from app.domain.money import FxRates, Money
from app.domain.ranking import RankedOption
from app.domain.states import BookingState
from app.domain.time_utils import format_ist
from app.ports.callback_store import CallbackStorePort
from app.ports.clock import ClockPort
from app.ports.notifier import NotifierPort
from app.ports.payments import PaymentsPort
from app.ports.preference_parser import PreferenceParserPort
from app.ports.repository import RepositoryPort
from app.usecases.book_option import book_option
from app.usecases.provider_registry import ProviderRegistry

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "ap:"
MAX_CALLBACK_BYTES = 64

_BOT_TOKEN_PATH_RE = re.compile(r"(/file)?/bot[^/\s?#]+")


class TelegramAPIError(RuntimeError):
    """Sanitized Telegram API error guaranteed not to contain the bot token."""


def redact_telegram_token(text: str, token: str = "") -> str:
    """Redact Telegram bot tokens from URLs, logs, and error messages."""
    redacted = _BOT_TOKEN_PATH_RE.sub(lambda m: f"{m.group(1) or ''}/bot<REDACTED>", text)
    if token:
        redacted = redacted.replace(token, "<REDACTED>")
    return redacted


class TelegramTokenRedactingFilter(logging.Filter):
    """Logging filter that strips Telegram bot tokens from formatted log records."""

    def __init__(self, token: str = "") -> None:
        super().__init__()
        self._token = token

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        cleaned = redact_telegram_token(rendered, self._token)
        if cleaned != rendered:
            record.msg = cleaned
            record.args = ()
        if record.exc_text:
            record.exc_text = redact_telegram_token(record.exc_text, self._token)
        return True


def configure_telegram_logging(token: str = "") -> None:
    """Suppress verbose httpx/httpcore request logging and attach a token-redaction filter."""
    for name in ("httpx", "httpcore"):
        lg = logging.getLogger(name)
        if lg.level == logging.NOTSET or lg.level < logging.WARNING:
            lg.setLevel(logging.WARNING)
    redactor = TelegramTokenRedactingFilter(token)
    for target in (
        logging.getLogger(),
        logging.getLogger("httpx"),
        logging.getLogger("httpcore"),
        logger,
    ):
        if not any(isinstance(f, TelegramTokenRedactingFilter) for f in target.filters):
            target.addFilter(redactor)


@dataclass(frozen=True, slots=True)
class CallbackHandlingResult:
    outcome: str
    message: str


class TelegramNotifier:
    """Sends IST recovery updates and inline approval keyboards via Telegram Bot API."""

    def __init__(
        self,
        *,
        bot_token: str,
        callback_store: CallbackStorePort,
        timeout_seconds: float = 15.0,
        api_base_url: str = "https://api.telegram.org",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        configure_telegram_logging(self._bot_token)
        self._callbacks = callback_store
        self._api_url = f"{api_base_url.rstrip('/')}/bot{self._bot_token}"
        self._client = httpx.Client(
            timeout=timeout_seconds,
            trust_env=False,
            transport=transport,
        )

    @property
    def enabled(self) -> bool:
        return bool(self._bot_token)

    def close(self) -> None:
        self._client.close()

    def _send_message(
        self,
        chat_id: str | None,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if not self.enabled or not chat_id:
            return
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._client.post(f"{self._api_url}/sendMessage", json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            safe_msg = redact_telegram_token(str(exc), self._bot_token)
            raise TelegramAPIError(f"Telegram sendMessage failed: {safe_msg}") from None

    def _build_option_keyboard(
        self,
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
    ) -> dict[str, Any] | None:
        if not trip.linked_telegram_user_id or booking.approval_expires_at_utc is None:
            return None
        rows: list[list[dict[str, str]]] = []
        for idx, item in enumerate(ranked_options, start=1):
            tok = self._callbacks.create_token(
                booking_id=booking.booking_id,
                booking_version=booking.version,
                option_id=item.option.option_id,
                expected_telegram_user_id=trip.linked_telegram_user_id,
                expires_at_utc=booking.approval_expires_at_utc,
            )
            cb_data = f"{CALLBACK_PREFIX}{tok.token}"
            if len(cb_data.encode("utf-8")) > MAX_CALLBACK_BYTES:
                raise ValueError("callback_data exceeds Telegram 64-byte limit")
            tag = " [MOCK]" if item.option.provider in {"fake", "mock_airline"} else ""
            rows.append(
                [
                    {
                        "text": (
                            f"Approve #{idx}: {item.option.service_code} "
                            f"({item.converted_price}){tag}"
                        ),
                        "callback_data": cb_data,
                    }
                ]
            )
        return {"inline_keyboard": rows}

    def send_options(
        self,
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
        explanation: str,
    ) -> None:
        expiry_ist = (
            format_ist(booking.approval_expires_at_utc)
            if booking.approval_expires_at_utc
            else "in 10 min"
        )
        lines = [
            f"Flight {trip.flight_number} ({trip.origin}->{trip.destination}) cancelled.",
            "MOCK/TEST MODE — no real ticket will be issued.",
            explanation,
            f"Approval expires: {expiry_ist}",
        ]
        kb = self._build_option_keyboard(trip, booking, ranked_options)
        self._send_message(trip.linked_telegram_user_id, "\n".join(lines), reply_markup=kb)

    def send_no_options(self, trip: Trip, booking: Booking, reason: str) -> None:
        self._send_message(
            trip.linked_telegram_user_id,
            f"No replacement options found for {trip.flight_number}: {reason} Nothing booked.",
        )

    def send_price_change(
        self,
        trip: Trip,
        booking: Booking,
        old_price: Money,
        new_price: Money,
        ranked_options: Sequence[RankedOption],
    ) -> None:
        expiry_ist = (
            format_ist(booking.approval_expires_at_utc)
            if booking.approval_expires_at_utc
            else "in 10 min"
        )
        text = (
            f"Price rose from {old_price} to {new_price} during re-check. "
            f"Please approve again (expires {expiry_ist})."
        )
        kb = self._build_option_keyboard(trip, booking, ranked_options)
        self._send_message(trip.linked_telegram_user_id, text, reply_markup=kb)

    def send_option_unavailable(
        self,
        trip: Trip,
        booking: Booking,
        gone_option: Option,
        ranked_options: Sequence[RankedOption],
    ) -> None:
        text = (
            f"Option {gone_option.service_code} is no longer available. "
            "Please select one of the updated options."
        )
        kb = self._build_option_keyboard(trip, booking, ranked_options)
        self._send_message(trip.linked_telegram_user_id, text, reply_markup=kb)

    def send_expired(self, trip: Trip, booking: Booking) -> None:
        self._send_message(
            trip.linked_telegram_user_id,
            f"Approval expired for {trip.flight_number}. Nothing was booked.",
        )

    def send_booking_confirmed(self, trip: Trip, booking: Booking) -> None:
        self._send_message(
            trip.linked_telegram_user_id,
            f"Booking CONFIRMED (MOCK/TEST) for {trip.flight_number}. "
            f"Ref: {booking.provider_booking_ref}.",
        )

    def send_booking_failed(self, trip: Trip, booking: Booking, reason: str) -> None:
        self._send_message(
            trip.linked_telegram_user_id,
            f"Booking FAILED for {trip.flight_number}: {reason}. "
            f"Payment status: {booking.payment_status.value}.",
        )

    def send_booking_unknown(self, trip: Trip, booking: Booking) -> None:
        self._send_message(
            trip.linked_telegram_user_id,
            f"Booking status is UNKNOWN for {trip.flight_number}. "
            "Payment stays held while we verify status.",
        )

    def send_manual_review_required(self, trip: Trip, booking: Booking) -> None:
        self._send_message(
            trip.linked_telegram_user_id,
            f"Booking for {trip.flight_number} needs manual review. "
            "Payment remains held; no automatic rebooking will occur.",
        )


class TelegramPoller:
    """Long-polling Telegram Bot API consumer validating callback queries securely."""

    def __init__(
        self,
        *,
        bot_token: str,
        callback_store: CallbackStorePort,
        repo: RepositoryPort,
        registry: ProviderRegistry,
        payments: PaymentsPort,
        notifier: NotifierPort,
        clock: ClockPort,
        preference_parser: PreferenceParserPort | None = None,
        fx_rates: FxRates | None = None,
        api_base_url: str = "https://api.telegram.org",
        poll_timeout_seconds: int = 25,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        configure_telegram_logging(self._bot_token)
        self._callbacks = callback_store
        self._repo = repo
        self._registry = registry
        self._payments = payments
        self._notifier = notifier
        self._clock = clock
        self._parser = preference_parser
        self._fx_rates = fx_rates
        self._poll_timeout = poll_timeout_seconds
        self._api_url = f"{api_base_url.rstrip('/')}/bot{self._bot_token}"
        self._client = httpx.Client(
            timeout=float(poll_timeout_seconds + 10),
            trust_env=False,
            transport=transport,
        )

    @property
    def enabled(self) -> bool:
        return bool(self._bot_token)

    def close(self) -> None:
        self._client.close()

    def _answer_callback(self, callback_query_id: str, text: str, *, show_alert: bool) -> None:
        if not self.enabled or not callback_query_id:
            return
        try:
            resp = self._client.post(
                f"{self._api_url}/answerCallbackQuery",
                json={
                    "callback_query_id": callback_query_id,
                    "text": text[:200],
                    "show_alert": show_alert,
                },
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning(
                "Failed to answer Telegram callback %s: %s",
                callback_query_id,
                redact_telegram_token(str(exc), self._bot_token),
            )

    def handle_callback_query(self, callback_query: dict[str, Any]) -> CallbackHandlingResult:
        cb_id = str(callback_query.get("id", ""))
        from_user = callback_query.get("from") or {}
        actor_id = str(from_user.get("id", "")).strip()
        data = str(callback_query.get("data", ""))

        # Reject forged / unknown callback format.
        if not data.startswith(CALLBACK_PREFIX):
            msg = "Invalid approval button."
            self._answer_callback(cb_id, msg, show_alert=True)
            return CallbackHandlingResult(outcome="forged", message=msg)

        raw_token = data[len(CALLBACK_PREFIX) :]
        tok = self._callbacks.get_token(raw_token)
        if tok is None:
            msg = "Invalid or unrecognized approval button."
            self._answer_callback(cb_id, msg, show_alert=True)
            return CallbackHandlingResult(outcome="forged", message=msg)

        # Reject wrong Telegram user BEFORE consuming the real user's token!
        if not actor_id or actor_id != tok.expected_telegram_user_id:
            msg = "You are not authorized to approve this booking."
            self._answer_callback(cb_id, msg, show_alert=True)
            return CallbackHandlingResult(outcome="wrong_user", message=msg)

        # Reject repeated tap on already-used button.
        if tok.used_at_utc is not None:
            msg = "This approval button was already processed."
            self._answer_callback(cb_id, msg, show_alert=False)
            return CallbackHandlingResult(outcome="repeated_tap", message=msg)

        booking = self._repo.get_booking(tok.booking_id)
        if booking is None:
            msg = "Booking not found."
            self._answer_callback(cb_id, msg, show_alert=True)
            return CallbackHandlingResult(outcome="not_found", message=msg)

        # Reject old/superseded button from an earlier offer round (e.g. after price change).
        if (
            booking.state is BookingState.SEARCHED
            and booking.approval_expires_at_utc != tok.expires_at_utc
        ):
            msg = "This approval button is outdated. Please use the latest options."
            self._answer_callback(cb_id, msg, show_alert=True)
            return CallbackHandlingResult(outcome="old_callback", message=msg)

        now = self._clock.now_utc()
        if not self._callbacks.mark_used(tok.token, now_utc=now):
            msg = "This approval button was already processed."
            self._answer_callback(cb_id, msg, show_alert=False)
            return CallbackHandlingResult(outcome="repeated_tap", message=msg)

        try:
            result = book_option(
                booking_id=tok.booking_id,
                option_id=tok.option_id,
                channel=ApprovalChannel.TELEGRAM,
                actor_id=actor_id,
                repo=self._repo,
                registry=self._registry,
                payments=self._payments,
                notifier=self._notifier,
                clock=self._clock,
                fx_rates=self._fx_rates,
                preference_parser=self._parser,
            )
        except UnauthorizedApprovalError:
            msg = "You are not authorized to approve this booking."
            self._answer_callback(cb_id, msg, show_alert=True)
            return CallbackHandlingResult(outcome="wrong_user", message=msg)

        messages = {
            "confirmed": f"Confirmed (MOCK/TEST): {result.detail or 'OK'}",
            "expired": "Approval expired. Nothing was booked.",
            "price_changed": "Price rose; please review and approve the updated option.",
            "option_unavailable": "Option unavailable; please pick an updated option.",
            "failed": f"Booking failed: {result.detail or 'payment released'}",
            "unknown": "Status unknown; payment stays held while we verify.",
            "already_processed": "Already processed.",
            "conflict": "Another option is already active or confirmed.",
        }
        msg = messages.get(result.status, f"Status: {result.status}")
        self._answer_callback(
            cb_id, msg, show_alert=result.status in {"expired", "price_changed", "failed"}
        )
        return CallbackHandlingResult(outcome=result.status, message=msg)

    def poll_once(
        self, *, offset: int | None = None
    ) -> tuple[int | None, list[CallbackHandlingResult]]:
        if not self.enabled:
            return offset, []
        params: dict[str, Any] = {
            "timeout": self._poll_timeout,
            "allowed_updates": ["callback_query"],
        }
        if offset is not None:
            params["offset"] = offset
        try:
            resp = self._client.get(f"{self._api_url}/getUpdates", params=params)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            safe_msg = redact_telegram_token(str(exc), self._bot_token)
            raise TelegramAPIError(f"Telegram getUpdates failed: {safe_msg}") from None
        body = resp.json()
        if not body.get("ok"):
            return offset, []
        next_offset = offset
        results: list[CallbackHandlingResult] = []
        for update in body.get("result", []):
            update_id = int(update["update_id"])
            next_offset = update_id + 1 if next_offset is None else max(next_offset, update_id + 1)
            cb = update.get("callback_query")
            if isinstance(cb, dict):
                results.append(self.handle_callback_query(cb))
        return next_offset, results
