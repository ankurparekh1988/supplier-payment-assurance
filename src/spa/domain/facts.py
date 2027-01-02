"""Typed facts: what a model may be shown as trusted values, with no free text in them.

A string in the facts is a closed code, a run ref or a period, nothing else. The type
lives in the domain so the AI boundary's request type and the agent's pack share it.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from spa.domain.cases import Family, IncompleteReason, LineRole, MemberReversal, ReversalSource
from spa.domain.duplicates import POLICIES, Rule, Severity
from spa.domain.rules import TOPICS

REF = re.compile(r"[cpftr][0-9]{1,3}")
"""A ref: c (case), p (payment), f (flag), t (text slot) or r (rule clause), then up to
three digits."""
PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_KEY = re.compile(r"[a-z][a-z_]{0,31}")
OPEN_STATUSES = frozenset({"REVIEW_REQUIRED", "INCOMPLETE"})
"""Case statuses an agent may read; any other is ``case_closed``."""

CODES: frozenset[str] = frozenset(
    {
        *(m.value for m in Family),
        *(m.value for m in LineRole),
        *(m.value for m in MemberReversal),
        *(m.value for m in ReversalSource),
        *(m.value for m in IncompleteReason),
        *(m.value for m in Severity),
        *(m.name for m in Rule),
        *OPEN_STATUSES,
        "CANDIDATE",
        "SUPPRESSED_REVERSAL",
        *POLICIES,
        *TOPICS,
        "SYNTHETIC",
        "PUBLISHED",
    }
)
"""Every string a fact may hold besides a ref or a period: closed sets only."""


def _check(value: Any) -> None:
    if value is None or isinstance(value, bool | int):
        return
    if isinstance(value, date) and not isinstance(value, datetime):
        return
    if isinstance(value, str):
        if value in CODES or REF.fullmatch(value) or PERIOD.fullmatch(value):
            return
        raise ValueError("a fact may hold only a closed code, a ref or a period")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or not _KEY.fullmatch(key):
                raise ValueError("a fact key must be a lower-case name")
            _check(item)
        return
    if isinstance(value, list | tuple):
        for item in value:
            _check(item)
        return
    raise TypeError(f"a fact can't hold {type(value).__name__}")


def _plain(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(v) for v in value]
    return value


@dataclass(frozen=True, slots=True)
class TypedFacts:
    """Facts for the model, with no free text anywhere in them.

    Attributes:
        value (Mapping[str, Any]): Nested mappings and lists of integers, booleans,
            dates, None, closed codes, refs and periods.
    """

    value: Mapping[str, Any]

    def __post_init__(self) -> None:
        """Refuse any value that could carry text.

        Raises:
            ValueError: For any other string, or a key that isn't a lower-case name.
            TypeError: For any other type.
        """
        _check(self.value)

    def as_json(self) -> Any:
        """The facts as plain JSON values (dates as ISO strings)."""
        return _plain(self.value)
