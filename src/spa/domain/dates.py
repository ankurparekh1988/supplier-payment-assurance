"""Date and time rules: UTC system timestamps, calendar business dates.

Payment, invoice and Companies House dates are plain ``date`` values with their
source's meaning. System timestamps are timezone-aware UTC. Rule windows count
calendar days in Europe/London.
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

LONDON = ZoneInfo("Europe/London")


def require_utc(timestamp: datetime) -> datetime:
    """Return the timestamp in UTC, provided it is timezone-aware with a zero offset.

    A zone that merely has a zero offset right now (Europe/London in winter) is
    converted to UTC, so the value can't drift to +01:00 after date arithmetic.

    Args:
        timestamp (datetime): A system timestamp.

    Returns:
        datetime: The same instant with ``tzinfo=UTC``.

    Raises:
        ValueError: If the timestamp is naive or not in UTC.
    """
    offset = timestamp.utcoffset()
    if offset is None:
        raise ValueError("timestamp must be timezone-aware")
    if offset.total_seconds() != 0:
        raise ValueError("timestamp must be in UTC")
    return timestamp.astimezone(UTC)


def london_date(timestamp: datetime) -> date:
    """Return the Europe/London calendar date of a UTC timestamp.

    Late-evening UTC times in summer fall on the next London day, so rules that
    group by day use this rather than the UTC date.

    Args:
        timestamp (datetime): A timezone-aware UTC timestamp.

    Returns:
        date: The calendar date in London.

    Raises:
        ValueError: If the timestamp is naive or not in UTC.
    """
    return require_utc(timestamp).astimezone(LONDON).date()


def days_between(first: date, second: date) -> int:
    """Return the absolute number of calendar days between two dates.

    Args:
        first (date): One business date.
        second (date): The other business date.

    Returns:
        int: Whole calendar days apart, never negative.
    """
    return abs((second - first).days)


def utc_from_iso(text: str) -> datetime:
    """Parse an ISO 8601 timestamp that must carry a UTC offset.

    Args:
        text (str): For example ``2026-11-30T12:00:00Z``.

    Returns:
        datetime: The timezone-aware UTC timestamp.

    Raises:
        ValueError: If the text is not ISO 8601 or not UTC.
    """
    return require_utc(datetime.fromisoformat(text))
