"""Strict parsing of published council values, shared by the council mappings.

Pure: no I/O, no clock, no logging. Each function takes one field exactly as published,
trims surrounding whitespace and either returns the typed value or raises
:class:`ParseError` with the rejection code and the common-schema field. Nothing is
guessed. Which fields a council requires, its column positions, its allowed values and
its publication basis stay in that council's mapping.

These are rules for published source files, not the API's money input rules. ``Money``
remains the only authority for rounding, precision and bounds.
"""

import re
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Final

from spa.app.normalize import Code, Field
from spa.domain.money import Money, MoneyError

MAX_TEXT: Final = 500
"""Longest carried text value, in characters, after trimming (the database's limit)."""

_AMOUNT = re.compile(r"-?[0-9]+(\.[0-9]+)?", re.ASCII)
_DAY_MONTH_YEAR = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})", re.ASCII)


class ParseError(Exception):
    """A published value that can't be carried: its rejection code and field."""

    def __init__(self, code: Code, field: Field | None = None) -> None:
        """Record why and where.

        Args:
            code (Code): The rejection code.
            field (Field | None): The common-schema field, or None for a record-level code.
        """
        super().__init__(code.value)
        self.code = code
        self.field = field


# Pure parses of a trimmed value, memoized: a month repeats few dates and many amounts,
# and Money and date are immutable. A failure is returned as its code, never cached
# as an exception. Bounded, so no file can grow them without limit.
@lru_cache(maxsize=8192)
def _parse_money(value: str) -> Money | Code | None:
    if not value:
        return None
    if not _AMOUNT.fullmatch(value):
        return Code.INVALID_FORMAT
    try:
        return Money(Decimal(value))
    except MoneyError:
        return Code.OUT_OF_RANGE


@lru_cache(maxsize=1024)
def _parse_day_month_year(value: str) -> date | Code:
    if not value:
        return Code.MISSING_VALUE
    shape = _DAY_MONTH_YEAR.fullmatch(value)
    if shape is None:
        return Code.INVALID_FORMAT
    day, month, year = (int(part) for part in shape.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return Code.INVALID_FORMAT


def optional_text(value: str, field: Field) -> str | None:
    """Trim a text value; empty is absent.

    Args:
        value (str): The value as published.
        field (Field): The field it fills.

    Returns:
        str | None: The trimmed text, or None if empty.

    Raises:
        ParseError: ``TOO_LONG`` beyond :data:`MAX_TEXT` characters.
    """
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_TEXT:
        raise ParseError(Code.TOO_LONG, field)
    return value


def optional_money(value: str, field: Field) -> Money | None:
    """Parse a published amount exactly: ASCII digits, an optional sign and decimals.

    Any number of published decimal places is allowed; ``Money`` rounds half-even to the
    penny and enforces its bounds.

    Args:
        value (str): The value as published.
        field (Field): The field it fills.

    Returns:
        Money | None: The amount, or None if empty.

    Raises:
        ParseError: ``INVALID_FORMAT`` for any other shape, ``OUT_OF_RANGE`` outside
            ``Money``'s bounds after rounding.
    """
    parsed = _parse_money(value.strip())
    if isinstance(parsed, Code):
        raise ParseError(parsed, field)
    return parsed


def day_month_year(value: str, field: Field) -> date:
    """Parse a required ``DD/MM/YYYY`` date, with exactly two, two and four digits.

    Args:
        value (str): The value as published.
        field (Field): The field it fills.

    Returns:
        date: The calendar date.

    Raises:
        ParseError: ``MISSING_VALUE`` if empty; ``INVALID_FORMAT`` for another shape or
            a date that doesn't exist.
    """
    parsed = _parse_day_month_year(value.strip())
    if isinstance(parsed, Code):
        raise ParseError(parsed, field)
    return parsed
