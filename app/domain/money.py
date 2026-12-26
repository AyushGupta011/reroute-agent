"""Money and explicit currency conversion helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.domain.errors import CurrencyMismatchError, ValidationError

_QUANT = Decimal("0.01")


def _normalize_currency(currency: str) -> str:
    code = currency.strip().upper()
    if len(code) != 3 or not code.isascii() or not code.isalpha():
        raise ValidationError(f"Invalid ISO currency code: {currency!r}")
    return code


@dataclass(frozen=True, slots=True)
class Money:
    """Monetary value with explicit currency. Never implicitly converts currencies."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        try:
            dec = self.amount if isinstance(self.amount, Decimal) else Decimal(str(self.amount))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValidationError(f"Invalid money amount: {self.amount!r}") from exc
        if not dec.is_finite():
            raise ValidationError(f"Money amount must be finite: {self.amount!r}")
        if dec < 0:
            raise ValidationError(f"Money amount must be non-negative: {dec}")
        object.__setattr__(self, "amount", dec.quantize(_QUANT, rounding=ROUND_HALF_UP))
        object.__setattr__(self, "currency", _normalize_currency(self.currency))

    def _assert_same_currency(self, other: Money) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(
                f"Cannot compare or combine {self.currency} and {other.currency} "
                "without an explicit FX conversion"
            )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._assert_same_currency(other)
        return self.amount < other.amount

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._assert_same_currency(other)
        return self.amount <= other.amount

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._assert_same_currency(other)
        return self.amount > other.amount

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._assert_same_currency(other)
        return self.amount >= other.amount

    def __add__(self, other: Money) -> Money:
        self._assert_same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._assert_same_currency(other)
        if self.amount < other.amount:
            raise ValidationError("Money subtraction would produce a negative amount")
        return Money(self.amount - other.amount, self.currency)

    def __str__(self) -> str:
        return f"{self.currency} {self.amount:.2f}"


class FxRates:
    """Explicit directed FX conversion table. Refuses missing pairs."""

    def __init__(self, rates: Mapping[tuple[str, str], Decimal | str | float] | None = None):
        normalized: dict[tuple[str, str], Decimal] = {}
        for (src, dst), rate in (rates or {}).items():
            pair = (_normalize_currency(src), _normalize_currency(dst))
            try:
                dec_rate = rate if isinstance(rate, Decimal) else Decimal(str(rate))
            except (InvalidOperation, TypeError, ValueError) as exc:
                raise ValidationError(f"Invalid FX rate for {pair}: {rate!r}") from exc
            if not dec_rate.is_finite() or dec_rate <= 0:
                raise ValidationError(f"FX rate for {pair} must be positive and finite")
            normalized[pair] = dec_rate
        self._rates = normalized

    def convert(self, money: Money, target_currency: str) -> Money:
        """Convert money to target_currency using an explicit configured rate."""
        target = _normalize_currency(target_currency)
        if money.currency == target:
            return money
        rate = self._rates.get((money.currency, target))
        if rate is None:
            raise CurrencyMismatchError(
                f"No explicit FX rate configured to convert {money.currency} to {target}"
            )
        return Money(money.amount * rate, target)
