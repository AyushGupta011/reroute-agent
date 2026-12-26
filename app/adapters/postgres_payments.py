"""Postgres-backed simulated payment adapter shared safely across concurrent workers."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Engine, select
from sqlalchemy.orm import sessionmaker

from app.adapters.db_models import SimulatedPaymentOpRow, SimulatedPaymentRow
from app.domain.models import PaymentStatus
from app.domain.money import Money
from app.ports.results import PaymentResult


class PostgresSimulatedPayments:
    """Durable simulated payment ledger supporting idempotent hold/capture/release/refund."""

    def __init__(self, engine: Engine) -> None:
        self._session_factory = sessionmaker(engine, expire_on_commit=False)

    def _cached_op(self, session, operation: str, idempotency_key: str) -> PaymentResult | None:
        row = session.get(SimulatedPaymentOpRow, (operation, idempotency_key))
        if row is None:
            return None
        return PaymentResult(
            success=row.success,
            status=PaymentStatus(row.status),
            payment_ref=row.payment_ref,
            error_message=row.error_message,
        )

    def _save_op(self, session, operation: str, idempotency_key: str, res: PaymentResult) -> None:
        session.add(
            SimulatedPaymentOpRow(
                operation=operation,
                idempotency_key=idempotency_key,
                payment_ref=res.payment_ref,
                success=res.success,
                status=res.status.value,
                error_message=res.error_message,
                created_at_utc=datetime.now(UTC),
            )
        )

    def get_payment_status(
        self,
        *,
        idempotency_key: str | None = None,
        payment_ref: str | None = None,
    ) -> PaymentResult:
        with self._session_factory() as session:
            row = None
            if payment_ref is not None:
                row = session.get(SimulatedPaymentRow, payment_ref)
            elif idempotency_key is not None:
                row = session.scalar(
                    select(SimulatedPaymentRow).where(
                        SimulatedPaymentRow.hold_idempotency_key == idempotency_key
                    )
                )
            if row is None:
                return PaymentResult(success=True, status=PaymentStatus.NONE)
            return PaymentResult(
                success=True,
                status=PaymentStatus(row.status),
                payment_ref=row.payment_ref,
            )

    def hold(self, *, idempotency_key: str, amount: Money, user_id: str) -> PaymentResult:
        now = datetime.now(UTC)
        with self._session_factory() as session, session.begin():
            cached = self._cached_op(session, "hold", idempotency_key)
            if cached is not None:
                return cached
            existing = session.scalar(
                select(SimulatedPaymentRow)
                .where(SimulatedPaymentRow.hold_idempotency_key == idempotency_key)
                .with_for_update()
            )
            if existing is not None:
                res = PaymentResult(
                    success=True,
                    status=PaymentStatus(existing.status),
                    payment_ref=existing.payment_ref,
                )
                self._save_op(session, "hold", idempotency_key, res)
                return res
            ref = f"PAY-{uuid4().hex[:10].upper()}"
            session.add(
                SimulatedPaymentRow(
                    payment_ref=ref,
                    hold_idempotency_key=idempotency_key,
                    user_id=user_id,
                    amount=amount.amount,
                    currency=amount.currency,
                    status=PaymentStatus.HELD.value,
                    created_at_utc=now,
                    updated_at_utc=now,
                )
            )
            res = PaymentResult(success=True, status=PaymentStatus.HELD, payment_ref=ref)
            self._save_op(session, "hold", idempotency_key, res)
            return res

    def capture(self, *, payment_ref: str, idempotency_key: str) -> PaymentResult:
        with self._session_factory() as session, session.begin():
            cached = self._cached_op(session, "capture", idempotency_key)
            if cached is not None:
                return cached
            row = session.scalar(
                select(SimulatedPaymentRow)
                .where(SimulatedPaymentRow.payment_ref == payment_ref)
                .with_for_update()
            )
            if row is None:
                return PaymentResult(
                    success=False,
                    status=PaymentStatus.NONE,
                    error_message=f"Unknown payment_ref: {payment_ref}",
                )
            if row.status == PaymentStatus.CAPTURED.value:
                res = PaymentResult(
                    success=True, status=PaymentStatus.CAPTURED, payment_ref=payment_ref
                )
                self._save_op(session, "capture", idempotency_key, res)
                return res
            if row.status != PaymentStatus.HELD.value:
                return PaymentResult(
                    success=False,
                    status=PaymentStatus(row.status),
                    payment_ref=payment_ref,
                    error_message=f"Cannot capture payment in status {row.status}",
                )
            row.status = PaymentStatus.CAPTURED.value
            row.updated_at_utc = datetime.now(UTC)
            res = PaymentResult(
                success=True, status=PaymentStatus.CAPTURED, payment_ref=payment_ref
            )
            self._save_op(session, "capture", idempotency_key, res)
            return res

    def _refund_in_session(
        self, session, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult:
        cached = self._cached_op(session, "refund", idempotency_key)
        if cached is not None:
            return cached
        row = session.scalar(
            select(SimulatedPaymentRow)
            .where(SimulatedPaymentRow.payment_ref == payment_ref)
            .with_for_update()
        )
        if row is None:
            return PaymentResult(
                success=False,
                status=PaymentStatus.NONE,
                error_message=f"Unknown payment_ref: {payment_ref}",
            )
        row.status = PaymentStatus.REFUNDED.value
        row.reason = reason
        row.updated_at_utc = datetime.now(UTC)
        res = PaymentResult(
            success=True, status=PaymentStatus.REFUNDED, payment_ref=payment_ref
        )
        self._save_op(session, "refund", idempotency_key, res)
        return res

    def release(
        self, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult:
        with self._session_factory() as session, session.begin():
            cached = self._cached_op(session, "release", idempotency_key)
            if cached is not None:
                return cached
            row = session.scalar(
                select(SimulatedPaymentRow)
                .where(SimulatedPaymentRow.payment_ref == payment_ref)
                .with_for_update()
            )
            if row is None:
                return PaymentResult(
                    success=False,
                    status=PaymentStatus.NONE,
                    error_message=f"Unknown payment_ref: {payment_ref}",
                )
            if row.status == PaymentStatus.CAPTURED.value:
                res = self._refund_in_session(
                    session,
                    payment_ref=payment_ref,
                    idempotency_key=idempotency_key,
                    reason=reason,
                )
                self._save_op(session, "release", idempotency_key, res)
                return res
            if row.status in {PaymentStatus.RELEASED.value, PaymentStatus.REFUNDED.value}:
                res = PaymentResult(
                    success=True, status=PaymentStatus(row.status), payment_ref=payment_ref
                )
                self._save_op(session, "release", idempotency_key, res)
                return res
            row.status = PaymentStatus.RELEASED.value
            row.reason = reason
            row.updated_at_utc = datetime.now(UTC)
            res = PaymentResult(
                success=True, status=PaymentStatus.RELEASED, payment_ref=payment_ref
            )
            self._save_op(session, "release", idempotency_key, res)
            return res

    def refund(
        self, *, payment_ref: str, idempotency_key: str, reason: str
    ) -> PaymentResult:
        with self._session_factory() as session, session.begin():
            return self._refund_in_session(
                session,
                payment_ref=payment_ref,
                idempotency_key=idempotency_key,
                reason=reason,
            )
