"""Duplicate review cases: grouping, member reversal statuses and potential exposure (FR-6).

A case groups SPA-09's published pairs into one question per underlying exposure. Pairs
connect within a **family** (rules 1-3 one supplier, rule 4 near-alias suppliers); a
suppressed pair connects members but never creates a case or exposure of its own. For a
case of amount ``a`` with ``n`` distinct members, ``m`` of them cancelled by a ``MATCHED``
credit from their own run, the potential exposure is ``(n - 1 - m) * a``: never a
confirmed loss.

Each member's reversal status comes from its own pinned run: the stored row, or, when the
run stored none, the same alignment and coverage rule detection used to decide not to
store it. A missing row is never assumed to be ``NONE``.

Everything here is pure and deterministic.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
)
from enum import StrEnum
from typing import Final

from spa.domain import duplicates as dup
from spa.domain.money import Money
from spa.domain.states import CaseState

EXPOSURE_LIMIT: Final = Decimal("100000000000000000")
"""|exposure| < 10**17: members per build (<= 40,000) times amounts below £1 trillion."""
_PENNY = Decimal("0.01")
# Explicit context: results never depend on the caller's decimal context, and anything
# inexact or out of range raises instead of rounding.
_CTX = Context(prec=34, traps=[InvalidOperation, Inexact, Overflow, DivisionByZero])


class Family(StrEnum):
    """Which pairs may connect into one case."""

    SAME_SUPPLIER = "SAME_SUPPLIER"
    NEAR_ALIAS = "NEAR_ALIAS"


FAMILY_OF: Final = {
    dup.Rule.SAME_SUPPLIER_REFERENCE: Family.SAME_SUPPLIER,
    dup.Rule.SAME_SUPPLIER_NEAR_REFERENCE: Family.SAME_SUPPLIER,
    dup.Rule.SAME_SUPPLIER_WINDOW: Family.SAME_SUPPLIER,
    dup.Rule.NEAR_ALIAS_WINDOW: Family.NEAR_ALIAS,
}


class MemberReversal(StrEnum):
    """A member payment's reversal status, from its own run (``UNKNOWN``: no run)."""

    MATCHED = "MATCHED"
    CONTESTED = "CONTESTED"
    AMBIGUOUS_CREDIT = "AMBIGUOUS_CREDIT"
    INCOMPLETE = "INCOMPLETE"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"


class ReversalSource(StrEnum):
    """Where a member's status came from."""

    ROW = "ROW"
    DERIVED = "DERIVED"
    NO_RUN = "NO_RUN"


class IncompleteReason(StrEnum):
    """Why a case can't be decided yet (closed set)."""

    GAP_TARGET = "GAP_TARGET"
    CREDIT_UNRESOLVED = "CREDIT_UNRESOLVED"
    MEMBER_UNTARGETED = "MEMBER_UNTARGETED"
    SCOPE_EDGE = "SCOPE_EDGE"


class Decision(StrEnum):
    """A reviewer's decision code (the requirements' recovery reason codes)."""

    NOT_DUPLICATE = "NOT_DUPLICATE"
    CREDIT_CLEARED = "CREDIT_CLEARED"
    DUPLICATE_RECOVERY_REQUESTED = "DUPLICATE_RECOVERY_REQUESTED"
    BUDGET_HOLDER_QUERY = "BUDGET_HOLDER_QUERY"


DECISION_STATUS: Final[dict[Decision, CaseState | None]] = {
    Decision.NOT_DUPLICATE: CaseState.DISMISSED_BY_HUMAN,
    Decision.CREDIT_CLEARED: CaseState.DISMISSED_BY_HUMAN,
    Decision.DUPLICATE_RECOVERY_REQUESTED: CaseState.CONFIRMED_BY_HUMAN,
    Decision.BUDGET_HOLDER_QUERY: None,
}
"""The status a decision moves the case to; None: non-final, status unchanged."""


class ExposureError(ValueError):
    """Raised when a value can't be an exact, bounded exposure."""


@dataclass(frozen=True, slots=True, order=True)
class Exposure:
    """A potential exposure in GBP: exact, 2 places, signed, below 10**17 in magnitude.

    Separate from ``Money`` (below £1 trillion), which a case total can exceed.

    Attributes:
        amount (Decimal): The amount in pounds, exactly 2 places.
    """

    amount: Decimal

    def __init__(self, value: Decimal | int | str) -> None:
        """Create an exposure.

        Args:
            value (Decimal | int | str): The amount in pounds, at most 2 places.

        Raises:
            ExposureError: If value is a float or bool, not finite, not a whole number of
                pennies, or not below 10**17 in magnitude.
        """
        object.__setattr__(self, "amount", _checked(value))

    @classmethod
    def zero(cls) -> Exposure:
        """Return £0.00.

        Returns:
            Exposure: Zero.
        """
        return cls(0)

    @classmethod
    def of(cls, money: Money) -> Exposure:
        """Return the exposure equal to an amount of money.

        Args:
            money (Money): The amount.

        Returns:
            Exposure: The same amount.
        """
        return cls(money.amount)

    def __add__(self, other: Exposure) -> Exposure:
        """Add exactly; raise ExposureError beyond the bound."""
        return Exposure(_op(_CTX.add, self.amount, other.amount))

    def __sub__(self, other: Exposure) -> Exposure:
        """Subtract exactly; raise ExposureError beyond the bound."""
        return Exposure(_op(_CTX.subtract, self.amount, other.amount))

    def times(self, count: int) -> Exposure:
        """Multiply by a whole number of copies.

        Args:
            count (int): The multiplier; may be zero or negative.

        Returns:
            Exposure: The product.

        Raises:
            ExposureError: Beyond the bound.
        """
        if isinstance(count, bool) or not isinstance(count, int):
            raise ExposureError("count must be an int")
        return Exposure(_op(_CTX.multiply, self.amount, Decimal(count)))

    def __str__(self) -> str:
        """Return the boundary form, e.g. ``"-5.00"``."""
        return f"{self.amount:f}"


def _op(fn: object, a: Decimal, b: Decimal) -> Decimal:
    try:
        return fn(a, b)  # type: ignore[operator, no-any-return]
    except (InvalidOperation, Inexact, Overflow) as exc:
        raise ExposureError("exposure arithmetic out of range") from exc


def _checked(value: object) -> Decimal:
    if isinstance(value, bool | float):
        raise ExposureError(f"exposure must not be built from {type(value).__name__}")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int | str):
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise ExposureError("not a decimal amount") from exc
    else:
        raise ExposureError(f"exposure must not be built from {type(value).__name__}")
    if not number.is_finite():
        raise ExposureError("exposure must be finite")
    if number.copy_abs() >= EXPOSURE_LIMIT:
        raise ExposureError("exposure out of range")
    try:
        return _CTX.quantize(number, _PENNY)
    except (InvalidOperation, Inexact) as exc:
        raise ExposureError("exposure must be a whole number of pennies") from exc


def unstored_reversal(
    policy: dup.SourcePolicy, row: dup.Row, slots: Sequence[dup.Slot]
) -> dup.Reversal:
    """Return the status detection gave a target payment it stored no reversal row for.

    SPA-09 stores no row for ``NONE`` or for ``INCOMPLETE`` with no credit relation seen.
    It chose between them with this rule: aligned and covered for 31 days each way over
    the run's own snapshot means ``NONE``; anything less is ``INCOMPLETE``.

    Args:
        policy (dup.SourcePolicy): The source policy of the payment's run.
        row (dup.Row): The payment, a target payment of that run.
        slots (Sequence[dup.Slot]): That run's stored slot snapshot.

    Returns:
        dup.Reversal: ``NONE`` or ``INCOMPLETE``.
    """
    state = {s.period: s.state for s in slots}
    window = timedelta(days=dup.N_REV)
    months = dup.slots_for(policy, row.date - window, row.date + window)
    covered = all(state.get(m) is dup.SlotState.CURRENT_RESOLVED for m in months)
    if dup.aligned(policy, row) and covered:
        return dup.Reversal.NONE
    return dup.Reversal.INCOMPLETE
