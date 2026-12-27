"""Telegram Bot API notifier and long-polling approval callback handler.

Uses opaque single-use tokens stored server-side (<= 64 bytes callback_data limit).
Messages use parse_mode="HTML" with strict escaping of all dynamic text.
Full TLS verification is always enabled.
"""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx

from app.domain.errors import UnauthorizedApprovalError
from app.domain.models import (
    ApprovalChannel,
    Booking,
    Option,
    PaymentStatus,
    TravelMode,
    Trip,
)
from app.domain.money import FxRates, Money
from app.domain.ranking import RankedOption
from app.domain.states import BookingState
from app.domain.time_utils import to_ist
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
_MOCK_SUFFIX_RE = re.compile(r"\s*\(mock\)\s*$", re.IGNORECASE)
_MOCK_PROVIDERS = frozenset({"fake", "mock_airline"})
_MOCK_FOOTER = "🧪 <i>Mock data: no real booking or payment</i>"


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


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _format_price(money: Money) -> str:
    amt = money.amount
    if money.currency == "INR":
        if amt == amt.to_integral_value():
            return f"₹{int(amt):,}"
        return f"₹{amt:,.2f}"
    if amt == amt.to_integral_value():
        return f"{money.currency} {int(amt):,}"
    return f"{money.currency} {Decimal(amt):,.2f}"


def _format_day(d: date) -> str:
    return f"{d.day} {d.strftime('%b')}"


def _format_ist_time(dt_utc: datetime, *, ref_date: date) -> str:
    ist = to_ist(dt_utc)
    hhmm = ist.strftime("%H:%M")
    if ist.date() != ref_date:
        return f"{hhmm} ({_format_day(ist.date())})"
    return hhmm


def _display_carrier(option: Option) -> str:
    if option.provider in _MOCK_PROVIDERS:
        return _MOCK_SUFFIX_RE.sub("", option.carrier).strip() or option.carrier
    return option.carrier


def _mode_emoji(mode: TravelMode) -> str:
    return "🚌" if mode is TravelMode.BUS else "✈️"


def _transfer_label(transfers: int) -> str:
    if transfers == 0:
        return "Direct"
    if transfers == 1:
        return "1 transfer"
    return f"{transfers} transfers"


def _format_option_block(idx: int, item: RankedOption, *, ref_date: date) -> str:
    opt = item.option
    carrier = _esc(_display_carrier(opt))
    code = _esc(opt.service_code)
    icon = _mode_emoji(opt.mode)
    dep = _esc(_format_ist_time(opt.departure_utc, ref_date=ref_date))
    arr = _esc(_format_ist_time(item.door_to_door_arrival_utc, ref_date=ref_date))
    price = _esc(_format_price(item.converted_price))
    transfers = _esc(_transfer_label(opt.transfers))
    return (
        f"<b>{idx}. {carrier} {code}</b> {icon}\n"
        f"🕒 {dep} departure · {arr} at destination\n"
        f"💰 {price} · {transfers}"
    )


def _has_mock_options(ranked_options: Sequence[RankedOption]) -> bool:
    return any(item.option.provider in _MOCK_PROVIDERS for item in ranked_options)


def _payment_outcome_sentence(status: PaymentStatus) -> str:
    if status is PaymentStatus.RELEASED:
        return "Simulated payment hold was released."
    if status is PaymentStatus.REFUNDED:
        return "Simulated payment was refunded."
    if status is PaymentStatus.NONE:
        return "No simulated payment was charged or held."
    if status is PaymentStatus.HELD:
        return "Simulated payment hold is still pending release (we will retry automatically)."
    return "Simulated payment was captured and needs refund processing."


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
        repo: RepositoryPort | None = None,
        timeout_seconds: float = 15.0,
        api_base_url: str = "https://api.telegram.org",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        configure_telegram_logging(self._bot_token)
        self._callbacks = callback_store
        self._repo = repo
        self._api_url = f"{api_base_url.rstrip('/')}/bot{self._bot_token}"
        self._sent_messages: dict[str, tuple[str, int]] = {}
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

    def remember_message(self, booking_id: str, chat_id: str, message_id: int) -> None:
        """Record the options message coordinates so later edits can remove its buttons."""
        self._sent_messages[booking_id] = (chat_id, message_id)

    def _send_message(
        self,
        chat_id: str | None,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        booking_id: str | None = None,
    ) -> int | None:
        if not self.enabled or not chat_id:
            return None
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            resp = self._client.post(f"{self._api_url}/sendMessage", json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            safe_msg = redact_telegram_token(str(exc), self._bot_token)
            raise TelegramAPIError(f"Telegram sendMessage failed: {safe_msg}") from None

        try:
            message_id = resp.json().get("result", {}).get("message_id")
        except Exception:
            message_id = None
        if booking_id and isinstance(message_id, int):
            self._sent_messages[booking_id] = (chat_id, message_id)
            return message_id
        return None

    def _edit_or_send(
        self,
        chat_id: str | None,
        booking_id: str,
        text: str,
        *,
        remove_buttons: bool = False,
    ) -> None:
        if not self.enabled or not chat_id:
            return
        saved = self._sent_messages.pop(booking_id, None)
        if saved is None:
            self._send_message(chat_id, text)
            return
        saved_chat_id, message_id = saved
        payload: dict[str, Any] = {
            "chat_id": saved_chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if remove_buttons:
            payload["reply_markup"] = {"inline_keyboard": []}
        try:
            resp = self._client.post(f"{self._api_url}/editMessageText", json=payload)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            safe_msg = redact_telegram_token(str(exc), self._bot_token)
            raise TelegramAPIError(f"Telegram editMessageText failed: {safe_msg}") from None

    def _build_option_keyboard(
        self,
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
    ) -> dict[str, Any] | None:
        if not trip.linked_telegram_user_id or booking.approval_expires_at_utc is None:
            return None
        rows: list[list[dict[str, str]]] = []
        for item in ranked_options:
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
            carrier = _display_carrier(item.option)
            price = _format_price(item.converted_price)
            rows.append(
                [
                    {
                        "text": f"✅ Book {carrier} · {price}",
                        "callback_data": cb_data,
                    }
                ]
            )
        return {"inline_keyboard": rows}

    def _format_options_message(
        self,
        header_lines: Sequence[str],
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
    ) -> str:
        ref_date = trip.flight_date
        blocks = ["\n".join(header_lines)]
        for idx, item in enumerate(ranked_options, start=1):
            blocks.append(_format_option_block(idx, item, ref_date=ref_date))

        footer: list[str] = []
        if booking.approval_expires_at_utc is not None:
            exp_text = _format_ist_time(booking.approval_expires_at_utc, ref_date=ref_date)
            footer.append(f"⏳ Approve by {_esc(exp_text)} IST")
        if _has_mock_options(ranked_options):
            footer.append(_MOCK_FOOTER)
        if footer:
            blocks.append("\n".join(footer))
        return "\n\n".join(blocks)

    def send_options(
        self,
        trip: Trip,
        booking: Booking,
        ranked_options: Sequence[RankedOption],
        explanation: str,
    ) -> None:
        header = [
            f"✈️ <b>Flight {_esc(trip.flight_number)} cancelled</b>",
            (
                f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
                f"{_esc(_format_day(trip.flight_date))}"
            ),
        ]
        text = self._format_options_message(header, trip, booking, ranked_options)
        kb = self._build_option_keyboard(trip, booking, ranked_options)
        self._send_message(
            trip.linked_telegram_user_id,
            text,
            reply_markup=kb,
            booking_id=booking.booking_id,
        )

    def send_no_options(self, trip: Trip, booking: Booking, reason: str) -> None:
        text = (
            f"✈️ <b>Flight {_esc(trip.flight_number)} cancelled</b>\n"
            f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
            f"{_esc(_format_day(trip.flight_date))}\n\n"
            f"No replacement options matched your rules.\n"
            f"{_esc(reason)}\n"
            "Nothing was booked."
        )
        self._send_message(trip.linked_telegram_user_id, text)

    def send_price_change(
        self,
        trip: Trip,
        booking: Booking,
        old_price: Money,
        new_price: Money,
        ranked_options: Sequence[RankedOption],
    ) -> None:
        header = [
            f"⚠️ <b>Price changed for Flight {_esc(trip.flight_number)}</b>",
            (
                f"{_esc(_format_price(old_price))} → {_esc(_format_price(new_price))} "
                f"· {_esc(trip.origin)} → {_esc(trip.destination)}"
            ),
        ]
        text = self._format_options_message(header, trip, booking, ranked_options)
        kb = self._build_option_keyboard(trip, booking, ranked_options)
        self._send_message(
            trip.linked_telegram_user_id,
            text,
            reply_markup=kb,
            booking_id=booking.booking_id,
        )

    def send_option_unavailable(
        self,
        trip: Trip,
        booking: Booking,
        gone_option: Option,
        ranked_options: Sequence[RankedOption],
    ) -> None:
        gone_label = f"{_display_carrier(gone_option)} {gone_option.service_code}"
        header = [
            f"⚠️ <b>{_esc(gone_label)} is no longer available</b>",
            f"Updated options for {_esc(trip.origin)} → {_esc(trip.destination)}:",
        ]
        text = self._format_options_message(header, trip, booking, ranked_options)
        kb = self._build_option_keyboard(trip, booking, ranked_options)
        self._send_message(
            trip.linked_telegram_user_id,
            text,
            reply_markup=kb,
            booking_id=booking.booking_id,
        )

    def send_expired(self, trip: Trip, booking: Booking) -> None:
        text = (
            "⏳ <b>Approval expired</b>\n"
            f"Flight {_esc(trip.flight_number)} · "
            f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
            f"{_esc(_format_day(trip.flight_date))}\n\n"
            "Nothing was booked and no simulated payment was held."
        )
        self._edit_or_send(
            trip.linked_telegram_user_id,
            booking.booking_id,
            text,
            remove_buttons=True,
        )

    def send_booking_confirmed(self, trip: Trip, booking: Booking) -> None:
        header = (
            "✅ <b>Booking confirmed</b>\n"
            f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
            f"{_esc(_format_day(trip.flight_date))}"
        )
        sections: list[str] = [header]

        is_mock = False
        if booking.selected_option is not None:
            opt = booking.selected_option
            is_mock = opt.provider in _MOCK_PROVIDERS
            icon = _mode_emoji(opt.mode)
            carrier = _esc(_display_carrier(opt))
            code = _esc(opt.service_code)
            dep = _esc(_format_ist_time(opt.departure_utc, ref_date=trip.flight_date))
            rules = self._repo.get_user_rules(trip.trip_id) if self._repo is not None else None
            buffer_min = rules.buffer_minutes if rules is not None else 0
            arr_dt = opt.door_to_door_arrival_utc(buffer_min)
            arr = _esc(_format_ist_time(arr_dt, ref_date=trip.flight_date))
            detail_lines = [
                f"<b>{carrier} {code}</b> {icon}",
                f"🕒 {dep} departure · {arr} at destination",
            ]
            if booking.quoted_price is not None:
                detail_lines.append(f"💰 {_esc(_format_price(booking.quoted_price))}")
            sections.append("\n".join(detail_lines))

        ref = _esc(booking.provider_booking_ref or "pending")
        sections.append(f"🎫 Reference: <code>{ref}</code>")

        if is_mock:
            sections.append(_MOCK_FOOTER)

        self._edit_or_send(
            trip.linked_telegram_user_id,
            booking.booking_id,
            "\n\n".join(sections),
            remove_buttons=True,
        )

    def send_booking_failed(self, trip: Trip, booking: Booking, reason: str) -> None:
        payment_note = _payment_outcome_sentence(booking.payment_status)
        lines = [
            f"❌ <b>Booking failed for Flight {_esc(trip.flight_number)}</b>",
            (
                f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
                f"{_esc(_format_day(trip.flight_date))}"
            ),
            "",
            f"Reason: {_esc(reason)}",
            f"💳 {_esc(payment_note)}",
        ]
        self._send_message(trip.linked_telegram_user_id, "\n".join(lines))

    def send_booking_unknown(self, trip: Trip, booking: Booking) -> None:
        lines = [
            f"⏳ <b>Booking status pending for Flight {_esc(trip.flight_number)}</b>",
            (
                f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
                f"{_esc(_format_day(trip.flight_date))}"
            ),
            "",
            "Checking your booking, please don't book again.",
            "💳 Simulated payment stays held until the status is confirmed.",
        ]
        self._send_message(trip.linked_telegram_user_id, "\n".join(lines))

    def send_manual_review_required(self, trip: Trip, booking: Booking) -> None:
        lines = [
            f"⚠️ <b>Manual review needed for Flight {_esc(trip.flight_number)}</b>",
            (
                f"{_esc(trip.origin)} → {_esc(trip.destination)} · "
                f"{_esc(_format_day(trip.flight_date))}"
            ),
            "",
            "Checking your booking, please don't book again.",
            "💳 Simulated payment remains held; no automatic rebooking will occur.",
        ]
        self._send_message(trip.linked_telegram_user_id, "\n".join(lines))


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

        # Repeated tap: short toast only, never sends a new message.
        if tok.used_at_utc is not None:
            msg = "Already handled."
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
            msg = "Already handled."
            self._answer_callback(cb_id, msg, show_alert=False)
            return CallbackHandlingResult(outcome="repeated_tap", message=msg)

        # Remember originating message coordinates so edits remove buttons even after restarts.
        msg_obj = callback_query.get("message")
        if isinstance(msg_obj, dict) and hasattr(self._notifier, "remember_message"):
            chat_obj = msg_obj.get("chat") or {}
            msg_id = msg_obj.get("message_id")
            chat_id = chat_obj.get("id")
            if isinstance(msg_id, int) and chat_id is not None:
                self._notifier.remember_message(tok.booking_id, str(chat_id), msg_id)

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
            "confirmed": f"Confirmed: {result.detail or 'OK'}",
            "expired": "Approval expired.",
            "price_changed": "Price changed; check updated options.",
            "option_unavailable": "Option unavailable; check updated options.",
            "failed": "Booking failed.",
            "unknown": "Checking your booking, please don't book again.",
            "already_processed": "Already handled.",
            "conflict": "Already handled.",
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
