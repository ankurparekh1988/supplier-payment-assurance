"""GBP money as an exact decimal value. Floats are rejected everywhere."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, Inexact, InvalidOperation
from typing import Annotated, Any

from pydantic import PlainSerializer, PlainValidator, WithJsonSchema

_PENNY = Decimal("0.01")
# Matches the numeric(14,2) columns: every amount, after rounding, is below £1 trillion.
_LIMIT = Decimal("1000000000000")
_MAX_WHOLE_POUNDS = 999_999_999_999
# The boundary string format, published unchanged in the API schema.
_BOUNDARY_REGEX = r"^-?[0-9]{1,12}(\.[0-9]{1,2})?$"
_BOUNDARY_PATTERN = re.compile(_BOUNDARY_REGEX)
# Explicit contexts, so results never depend on the caller's decimal context. 34 digits
# cover every bounded amount and any realistic running total exactly; anything inexact
# raises rather than rounding silently.
_ROUNDING = Context(prec=34, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation])
_EXACT = Context(prec=34, traps=[InvalidOperation, Inexact])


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
                below one trillion pounds in magnitude once rounded to the penny.
        """
        number = _to_decimal(value)
        # Checked before rounding too, so quantize never sees an oversized value.
        if number.copy_abs() >= _LIMIT:
            raise MoneyError("amount out of range")
        try:
            quantized = _ROUNDING.quantize(number, _PENNY)
        except InvalidOperation as exc:
            raise MoneyError("amount can't be rounded to the penny") from exc
        # 999999999999.995 rounds up to exactly £1 trillion: check the rounded value.
        if quantized.copy_abs() >= _LIMIT:
            raise MoneyError("amount out of range")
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
        return Money(_EXACT.add(self.amount, other.amount))

    def __sub__(self, other: Money) -> Money:
        """Return the exact difference of two amounts."""
        if not isinstance(other, Money):
            return NotImplemented
        return Money(_EXACT.subtract(self.amount, other.amount))

    def __neg__(self) -> Money:
        """Return the amount with its sign reversed (a credit for a payment)."""
        return Money(self.amount.copy_negate())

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

    Only the final total must be in range, so the result never depends on the order of
    the amounts: credits that cancel a large running total are fine.

    Args:
        amounts (Iterable[Money]): Amounts to add.

    Returns:
        Money: Their sum.

    Raises:
        MoneyError: If the final total is not below £1 trillion in magnitude.
    """
    exact = Decimal(0)
    for amount in amounts:
        exact = _EXACT.add(exact, amount.amount)
    return Money(exact)


def _money_from_boundary(value: Any) -> Money:
    """Parse a boundary value: a JSON string or integer.

    Python callers may also pass an existing Money or an exact Decimal.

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
    if number.copy_abs() >= _LIMIT:
        raise MoneyError("amount out of range")
    if number != _ROUNDING.quantize(number, _PENNY):
        raise MoneyError("amount has more than 2 decimal places")
    return Money(number)


GbpAmount = Annotated[
    Money,
    PlainValidator(_money_from_boundary),
    PlainSerializer(lambda money: str(money.amount), return_type=str),
    # What a client may send: a bounded integer or an exact decimal string.
    WithJsonSchema(
        {
            "anyOf": [
                {
                    "type": "integer",
                    "minimum": -_MAX_WHOLE_POUNDS,
                    "maximum": _MAX_WHOLE_POUNDS,
                },
                {"type": "string", "pattern": _BOUNDARY_REGEX},
            ],
            "examples": ["1250.00", 1250],
        },
        mode="validation",
    ),
    # What the service returns: always a string with exactly 2 decimal places.
    WithJsonSchema(
        {"type": "string", "pattern": r"^-?[0-9]{1,12}\.[0-9]{2}$", "examples": ["1250.00"]},
        mode="serialization",
    ),
]
"""Pydantic field type for money at a boundary: integer or exact string in, string out."""
