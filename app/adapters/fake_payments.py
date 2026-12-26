"""Simulated payment adapter with idempotent hold, capture, release, and refund."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from app.domain.models import PaymentStatus
from app.domain.money import Money
from app.ports.results import PaymentResult


@dataclass
class _PaymentRecord:
    payment_ref: str
    hold_idempotency_key: str
    user_id: str
    amount: Money
    status: PaymentStatus
    reason: str | None = None


class FakePayments:
    def __init__(self, *, fail_next_hold: bool = False) -> None:
        self.fail_next_hold = fail_next_hold
        self.fail_next_capture = False
        self.fail_next_release = False
        self.fail_next_refund = False
        self.simulate_lost_hold_response = False
        self.simulate_lost_capture_response = False
        self.simulate_lost_release_response = False
        self.lookup_error: Exception | None = None

        self._records: dict[str, _PaymentRecord] = {}
        self._by_hold_key: dict[str, str] = {}
        self._op_results: dict[tuple[str, str], PaymentResult] = {}

        self.hold_calls: list[str] = []
        self.capture_calls: list[tuple[str, str]] = []
        self.release_calls: list[tuple[str, str]] = []
        self.refund_calls: list[tuple[str, str]] = []

        self.before_hold_hook: Callable[[str], None] | None = None
        self.before_capture_hook: Callable[[str, str], None] | None = None
        self.before_release_hook: Callable[[str, str], None] | None = None

    def get_status(self, payment_ref: str) -> PaymentStatus | None:
        rec = self._records.get(payment_ref)
        return rec.status if rec is not None else None

    def get_amount(self, payment_ref: str) -> Money | None:
        rec = self._records.get(payment_ref)
        return rec.amount if rec is not None else None

    def get_payment_status(
        self,
        *,
        idempotency_key: str | None = None,
        payment_ref: str | None = None,
    ) -> PaymentResult:
        if self.lookup_error is not None:
            raise self.lookup_error
        ref = payment_ref
        if ref is None and idempotency_key is not None:
            ref = self._by_hold_key.get(idempotency_key)
        if ref is None or ref not in self._records:
            return PaymentResult(success=True, status=PaymentStatus.NONE)
        rec = self._records[ref]
        return PaymentResult(success=True, status=rec.status, payment_ref=rec.payment_ref)

    def hold(self, *, idempotency_key: str, amount: Money, user_id: str) -> PaymentResult:
        self.hold_calls.append(idempotency_key)
        if self.before_hold_hook is not None:
            self.before_hold_hook(idempotency_key)

        cached = self._op_results.get(("hold", idempotency_key))
        if cached is not None:
            return cached

        existing_ref = self._by_hold_key.get(idempotency_key)
        if existing_ref is not None:
            rec = self._records[existing_ref]
            result = PaymentResult(success=True, status=rec.status, payment_ref=rec.payment_ref)
            self._op_results[("hold", idempotency_key)] = result
            return result

        if self.fail_next_hold:
            self.fail_next_hold = False
            result = PaymentResult(
                success=False,
                status=PaymentStatus.NONE,
                error_message="Simulated payment hold declined",
            )
            self._op_results[("hold", idempotency_key)] = result
            return result

        ref = f"PAY-{uuid4().hex[:10].upper()}"
        self._records[ref] = _PaymentRecord(
            payment_ref=ref,
            hold_idempotency_key=idempotency_key,
            user_id=user_id,
            amount=amount,
            status=PaymentStatus.HELD,
        )
        self._by_hold_key[idempotency_key] = ref
        result = PaymentResult(success=True, status=PaymentStatus.HELD, payment_ref=ref)
        self._op_results[("hold", idempotency_key)] = result
        if self.simulate_lost_hold_response:
            self.simulate_lost_hold_response = False
            raise TimeoutError("Simulated lost hold response after payment held")
        return result

    def capture(self, *, payment_ref: str, idempotency_key: str) -> PaymentResult:
        self.capture_calls.append((payment_ref, idempotency_key))
        if self.before_capture_hook is not None:
            self.before_capture_hook(payment_ref, idempotency_key)

        cached = self._op_results.get(("capture", idempotency_key))
        if cached is not None:
            return cached

        rec = self._records.get(payment_ref)
        if rec is None:
            return PaymentResult(
                success=False,
                status=PaymentStatus.NONE,
                error_message=f"Unknown payment_ref: {payment_ref}",
            )
        if self.fail_next_capture:
            self.fail_next_capture = False
            return PaymentResult(
                success=False,
                status=rec.status,
                payment_ref=payment_ref,
                error_message="Simulated transient capture failure",
            )
        if rec.status is PaymentStatus.CAPTURED:
            result = PaymentResult(success=True, status=rec.status, payment_ref=payment_ref)
            self._op_results[("capture", idempotency_key)] = result
            return result
        if rec.status is not PaymentStatus.HELD:
            return PaymentResult(
                success=False,
                status=rec.status,
                payment_ref=payment_ref,
                error_message=f"Cannot capture payment in status {rec.status.value}",
            )
        rec.status = PaymentStatus.CAPTURED
        result = PaymentResult(success=True, status=rec.status, payment_ref=payment_ref)
        self._op_results[("capture", idempotency_key)] = result
        if self.simulate_lost_capture_response:
            self.simulate_lost_capture_response = False
            raise TimeoutError("Simulated lost capture response after capture")
        return result

    def release(
        self, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult:
        self.release_calls.append((payment_ref, idempotency_key))
        if self.before_release_hook is not None:
            self.before_release_hook(payment_ref, idempotency_key)

        cached = self._op_results.get(("release", idempotency_key))
        if cached is not None:
            return cached

        rec = self._records.get(payment_ref)
        if rec is None:
            return PaymentResult(
                success=False,
                status=PaymentStatus.NONE,
                error_message=f"Unknown payment_ref: {payment_ref}",
            )
        if self.fail_next_release:
            self.fail_next_release = False
            return PaymentResult(
                success=False,
                status=rec.status,
                payment_ref=payment_ref,
                error_message="Simulated transient release failure",
            )
        if rec.status is PaymentStatus.CAPTURED:
            return self.refund(
                payment_ref=payment_ref, idempotency_key=idempotency_key, reason=reason
            )
        if rec.status in {PaymentStatus.RELEASED, PaymentStatus.REFUNDED}:
            result = PaymentResult(success=True, status=rec.status, payment_ref=payment_ref)
            self._op_results[("release", idempotency_key)] = result
            return result
        rec.status = PaymentStatus.RELEASED
        rec.reason = reason
        result = PaymentResult(success=True, status=rec.status, payment_ref=payment_ref)
        self._op_results[("release", idempotency_key)] = result
        if self.simulate_lost_release_response:
            self.simulate_lost_release_response = False
            raise TimeoutError("Simulated lost release response after release")
        return result

    def refund(
        self, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult:
        self.refund_calls.append((payment_ref, idempotency_key))
        cached = self._op_results.get(("refund", idempotency_key))
        if cached is not None:
            return cached

        rec = self._records.get(payment_ref)
        if rec is None:
            return PaymentResult(
                success=False,
                status=PaymentStatus.NONE,
                error_message=f"Unknown payment_ref: {payment_ref}",
            )
        if self.fail_next_refund:
            self.fail_next_refund = False
            return PaymentResult(
                success=False,
                status=rec.status,
                payment_ref=payment_ref,
                error_message="Simulated transient refund failure",
            )
        rec.status = PaymentStatus.REFUNDED
        rec.reason = reason
        result = PaymentResult(success=True, status=rec.status, payment_ref=payment_ref)
        self._op_results[("refund", idempotency_key)] = result
        return result
