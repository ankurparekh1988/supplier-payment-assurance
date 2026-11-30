"""GBP money as an exact decimal value. Floats are rejected everywhere."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Annotated, Any

from pydantic import PlainSerializer, PlainValidator, WithJsonSchema

_PENNY = Decimal("0.01")
# Matches the numeric(14,2) columns: amounts must stay below one trillion pounds.
_LIMIT = Decimal("1000000000000")
# The boundary string format, identical to the published JSON schema pattern.
_BOUNDARY_PATTERN = re.compile(r"-?[0-9]+(\.[0-9]{1,2})?")


class MoneyError(ValueError):
    """Raised when a value can't be represented as exact GBP."""


def _to_decimal(value: object) -> Decimal:
    # bool is an int subclass; True as £1 would be a silent bug.
    if isinstance(value, bool | float):
        raise MoneyError(f"money must not be built from {type(value).__name__}")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation as exc:
            raise MoneyError("not a decimal amount") from exc
    else:
        raise MoneyError(f"money must not be built from {type(value).__name__}")
    if not number.is_finite():
        raise MoneyError("money must be finite")
    return number


@dataclass(frozen=True, slots=True, order=True)
class Money:
    """An exact amount in GBP, held at 2 decimal places.

    Values are rounded half-to-even (banker's rounding) to the penny on construction.
    Arithmetic is only defined between Money values, so a float can never enter a sum.

    Attributes:
        amount (Decimal): The amount in pounds, quantized to 2 decimal places.
    """

    amount: Decimal

    def __init__(self, value: Decimal | int | str) -> None:
        """Create a GBP amount.

        Args:
            value (Decimal | int | str): The amount in pounds.

        Raises:
            MoneyError: If value is a float, bool, non-finite, not a decimal, or not
                below one trillion pounds in magnitude.
        """
        number = _to_decimal(value)
        if abs(number) >= _LIMIT:
            # Also keeps quantize below the decimal context's precision limit.
            raise MoneyError("amount out of range")
        quantized = number.quantize(_PENNY, rounding=ROUND_HALF_EVEN)
        if quantized.is_zero():
            # Rounding -0.004 gives -0.00; store and print a plain 0.00.
            quantized = quantized.copy_abs()
        object.__setattr__(self, "amount", quantized)

    currency = "GBP"

    @classmethod
    def zero(cls) -> Money:
        """Return £0.00."""
        return cls(0)

    def __add__(self, other: Money) -> Money:
        """Return the exact sum of two amounts."""
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self.amount + other.amount)

    def __sub__(self, other: Money) -> Money:
        """Return the exact difference of two amounts."""
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self.amount - other.amount)

    def __neg__(self) -> Money:
        """Return the amount with its sign reversed (a credit for a payment)."""
        return Money(-self.amount)

    def __str__(self) -> str:
        """Return the amount as a plain decimal string, e.g. ``-12.50``."""
        return str(self.amount)

    def __repr__(self) -> str:
        """Return an unambiguous representation."""
        return f"Money('{self.amount}')"

    @property
    def is_negative(self) -> bool:
        """Return whether the amount is below zero."""
        return self.amount < 0


def total(amounts: Iterable[Money]) -> Money:
    """Return the exact total of the amounts, or £0.00 for none.

    Args:
        amounts (Iterable[Money]): Amounts to add.

    Returns:
        Money: Their sum.
    """
    result = Money.zero()
    for amount in amounts:
        result = result + amount
    return result


def _money_from_boundary(value: Any) -> Money:
    """Parse a boundary value (JSON string or integer, or an existing Money).

    Raises:
        MoneyError: If the value is a float (a JSON number with a fraction arrives as
            one) or is otherwise not exact.
    """
    if isinstance(value, Money):
        return value
    # Strings must match the published schema pattern exactly: no exponents,
    # underscores, signs other than "-", whitespace or non-ASCII digits.
    if isinstance(value, str) and not _BOUNDARY_PATTERN.fullmatch(value):
        raise MoneyError("amount must look like 1250 or 1250.50")
    # A request must be exact: more than 2 decimal places is rejected, not rounded.
    # (Normalizing published council data rounds instead, via Money(...).)
    number = _to_decimal(value)
    # Range first: quantize itself fails on very large values.
    if abs(number) >= _LIMIT:
        raise MoneyError("amount out of range")
    if number != number.quantize(_PENNY):
        raise MoneyError("amount has more than 2 decimal places")
    return Money(number)


GbpAmount = Annotated[
    Money,
    PlainValidator(_money_from_boundary),
    PlainSerializer(lambda money: str(money.amount), return_type=str),
    WithJsonSchema(
        {"type": "string", "pattern": r"^-?[0-9]+(\.[0-9]{1,2})?$", "examples": ["1250.00"]}
    ),
]
"""Pydantic field type for money at a boundary: string or integer in, string out."""
