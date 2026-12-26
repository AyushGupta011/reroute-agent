"""Simulated payment port with idempotency keys saved prior to each call."""

from typing import Protocol

from app.domain.money import Money
from app.ports.results import PaymentResult


class PaymentsPort(Protocol):
    def hold(self, *, idempotency_key: str, amount: Money, user_id: str) -> PaymentResult: ...

    def capture(self, *, payment_ref: str, idempotency_key: str) -> PaymentResult: ...

    def release(
        self, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult: ...

    def refund(
        self, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult: ...

    def get_payment_status(
        self,
        *,
        idempotency_key: str | None = None,
        payment_ref: str | None = None,
    ) -> PaymentResult: ...
