"""Screening rule ``screen-name/1``, check applicability and dated company status.

One deterministic rule scores a supplier's published spellings against company and
sanctions names: normalise both sides, then ``rapidfuzz.fuzz.token_set_ratio``, which
qualifies at 85 or more. A score is evidence, never an identity: only an operator's
confirmation, or one active company whose current name equals the supplier's exactly
after normalisation, links a supplier to a company.

Company and related checks apply only to suppliers with a company legal form (the
``name-norm/1`` forms on the final tokens). A payment date's status comes from the
incorporation and dissolution dates alone; a company's current status is shown beside
it, never applied to a past date.

The rule is pinned like ``name-norm/1``: a change to a step, the forms, the scorer, the
threshold or the Unicode database is a new rule version.
"""

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Final

from rapidfuzz import fuzz

from spa.domain.supplier_names import APOSTROPHES, LEGAL_FORMS

RULE_VERSION: Final = "screen-name/1"
THRESHOLD: Final = 85
"""Inclusive: a score of 85.0 qualifies, 84.99 doesn't."""
COMPANY_FORMS: Final = frozenset(form for _, form in LEGAL_FORMS)
CEASED: Final = frozenset({"dissolved", "converted-closed", "removed", "closed"})
"""Companies House statuses for a company that no longer exists."""
ACTIVE: Final = "active"
UNKNOWN: Final = "unknown"  # Companies House gave no status
EXPECTED_FINGERPRINT: Final = "4e362cfa0e5ba05e248457747260ccd4b34b4529737667c32b1265040229eea5"


def _latin(text: str) -> bool:
    # As name-norm/1: every Latin letter's Unicode name starts with "LATIN ".
    return all(
        not unicodedata.category(c).startswith("L") or unicodedata.name(c, "").startswith("LATIN ")
        for c in text
    )


def _collapse(text: str) -> str:
    mapped = "".join(
        " " if unicodedata.category(c)[0] == "Z" or unicodedata.category(c) in ("Cc", "Cf") else c
        for c in text
    )
    return " ".join(part for part in mapped.split(" ") if part)


def _fold_form(tokens: list[str]) -> list[str]:
    for spelling, form in LEGAL_FORMS:
        size = len(spelling)
        if len(tokens) > size and tuple(tokens[-size:]) == spelling:
            return [*tokens[:-size], form]
    return tokens


def normalise(name: str) -> str:
    """Return a published name's form under ``screen-name/1``.

    Latin names: NFKC, casefold, apostrophes deleted, Latin diacritics stripped, ``&``
    to "and", punctuation to space, whitespace collapsed, legal forms folded. Names with
    any other script keep their letters: NFKC, casefold and collapsed whitespace only.

    Args:
        name (str): A published spelling.

    Returns:
        str: The normalised form; empty when nothing is left.
    """
    text = unicodedata.normalize("NFKC", name).casefold()
    if not _latin(text):
        return _collapse(text)
    text = "".join(c for c in text if c not in APOSTROPHES)
    text = "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")
    text = text.replace("&", " and ")
    text = "".join(" " if unicodedata.category(c).startswith("P") else c for c in text)
    return " ".join(_fold_form(_collapse(text).split(" ")))


def score(left: str, right: str) -> float:
    """Score two published names: ``token_set_ratio`` of their normalised forms.

    Args:
        left (str): One name.
        right (str): The other.

    Returns:
        float: 0 to 100.
    """
    return float(fuzz.token_set_ratio(normalise(left), normalise(right)))


def qualifies(value: float) -> bool:
    """Say whether a score reaches the inclusive threshold.

    Args:
        value (float): A score.

    Returns:
        bool: True at 85 or more.
    """
    return value >= THRESHOLD


def company_form(name: str) -> bool:
    """Say whether a spelling ends in a company legal form (``ltd``, ``plc``, ``llp``).

    Args:
        name (str): A published spelling.

    Returns:
        bool: True when a form follows at least one other token.
    """
    tokens = normalise(name).split(" ")
    return len(tokens) > 1 and tokens[-1] in COMPANY_FORMS


def applies(aliases: Iterable[str]) -> bool:
    """Say whether company and related checks apply to a supplier.

    A current link never makes them apply: only a company legal form does.

    Args:
        aliases (Iterable[str]): The supplier's published spellings.

    Returns:
        bool: True when any spelling has a company legal form.
    """
    return any(company_form(a) for a in aliases)


@dataclass(frozen=True, slots=True)
class Listed:
    """One company in a Companies House search result.

    Attributes:
        number (str): Company number.
        name (str): Current registered name.
        status (str): Current status, as published (e.g. ``active``).
    """

    number: str
    name: str
    status: str


@dataclass(frozen=True, slots=True)
class Candidate:
    """A listed company whose name qualifies against a supplier spelling.

    Attributes:
        number (str): Company number.
        name (str): Current registered name.
        status (str): Current status.
        score (float): The best score against any of the supplier's spellings.
        exact (bool): Its normalised current name equals one of theirs.
    """

    number: str
    name: str
    status: str
    score: float
    exact: bool


@dataclass(frozen=True, slots=True)
class Assessment:
    """What a search says about a supplier, before any link.

    Attributes:
        candidates (tuple[Candidate, ...]): Qualifying companies, best first.
        auto_link (Candidate | None): The one active company whose current name equals
            the supplier's exactly, when the search was complete.
    """

    candidates: tuple[Candidate, ...]
    auto_link: Candidate | None

    @property
    def ambiguous(self) -> bool:
        """Two or more qualifying companies.

        Returns:
            bool: True when more than one candidate qualifies.
        """
        return len(self.candidates) > 1


_NUMBER = re.compile(r"^[A-Z0-9]{8}$")


def canonical_number(value: str) -> str | None:
    """Return a company number in Companies House's canonical form.

    Upper case, and an all-digit number padded to eight digits ("1234567" is
    "01234567"); anything else that isn't eight letters and digits is no number.

    Args:
        value (str): A number as typed or returned.

    Returns:
        str | None: The canonical number, or None when it isn't one.
    """
    text = value.strip().upper()
    if text.isdigit() and len(text) < 8:
        text = text.zfill(8)
    return text if _NUMBER.match(text) else None


def assess(aliases: Sequence[str], listed: Sequence[Listed], incomplete: bool) -> Assessment:
    """Score a search result against a supplier's spellings.

    Auto-links only when exactly one active company's normalised current name equals a
    normalised spelling, no other exact name has an unknown status, and the search was
    complete. Previous names aren't in ``listed``; dissolved companies, fuzzy scores
    (even 100) and two exact active companies never auto-link.

    Args:
        aliases (Sequence[str]): The supplier's published spellings.
        listed (Sequence[Listed]): Every company the search returned.
        incomplete (bool): The search didn't prove it read every result (page limit,
            a short or unusable page, or no total).

    Returns:
        Assessment: Qualifying candidates and any automatic link.
    """
    forms = {normalise(a) for a in aliases}
    found: dict[str, Candidate] = {}
    for item in listed:
        best = max(score(a, item.name) for a in aliases)
        if not qualifies(best) or item.number in found:
            continue
        found[item.number] = Candidate(
            item.number, item.name, item.status, best, normalise(item.name) in forms
        )
    candidates = tuple(sorted(found.values(), key=lambda c: (-c.score, c.number)))
    exact = [c for c in candidates if c.exact and c.status == ACTIVE]
    # An exact name whose status is unknown may be a second active company.
    unknown = any(c.exact and c.status == UNKNOWN for c in candidates)
    auto = exact[0] if len(exact) == 1 and not unknown and not incomplete else None
    return Assessment(candidates, auto)


def exact_current(aliases: Iterable[str], name: str, status: str) -> bool:
    """Say whether a profile still qualifies for an automatic link.

    Args:
        aliases (Iterable[str]): The supplier's published spellings.
        name (str): The profile's current registered name.
        status (str): The profile's current status.

    Returns:
        bool: Active, with a current name equal to a spelling after normalisation.
    """
    return status == ACTIVE and normalise(name) in {normalise(a) for a in aliases}


class DateStatus(StrEnum):
    """A company's existence on a payment date, from its dates only."""

    BEFORE_INCORPORATION = "BEFORE_INCORPORATION"
    EXISTED = "EXISTED"
    AFTER_DISSOLUTION = "AFTER_DISSOLUTION"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class CompanyDates:
    """The dates a profile reports, and its current status.

    Attributes:
        incorporated_on (date | None): Date of creation.
        dissolved_on (date | None): Date of cessation.
        status (str): Current status, as published.
    """

    incorporated_on: date | None
    dissolved_on: date | None
    status: str


def date_status(paid_on: date, company: CompanyDates) -> DateStatus:
    """Return whether the company existed on a payment date.

    Never backdates the current status: a company dissolved today existed on any
    earlier date from incorporation. Missing or contradictory dates give ``UNKNOWN``;
    nothing is inferred.

    Args:
        paid_on (date): The payment date.
        company (CompanyDates): The profile's dates.

    Returns:
        DateStatus: Before, during, after, or unknown.
    """
    start, end = company.incorporated_on, company.dissolved_on
    if start is None or (end is not None and end < start):
        return DateStatus.UNKNOWN
    if paid_on < start:
        return DateStatus.BEFORE_INCORPORATION
    if end is not None:
        return DateStatus.AFTER_DISSOLUTION if paid_on >= end else DateStatus.EXISTED
    if company.status in CEASED:
        return DateStatus.UNKNOWN
    return DateStatus.EXISTED


def fingerprint() -> str:
    """Return the fingerprint of the rule as it runs here.

    Returns:
        str: SHA-256, hex.
    """
    spec = {
        "rule": RULE_VERSION,
        "steps": [
            "NFKC; casefold",
            "branch: any non-LATIN letter -> collapse only",
            "apostrophes deleted; NFD; drop Mn; & -> and; P* -> space",
            "Z*, Cc, Cf -> space; collapse; trim",
            "legal-form spelling on final tokens",
        ],
        "apostrophes": sorted(ord(c) for c in APOSTROPHES),
        "legal_forms": [[list(s), f] for s, f in LEGAL_FORMS],
        "scorer": "rapidfuzz.fuzz.token_set_ratio",
        "threshold": THRESHOLD,
        "unicode": unicodedata.unidata_version,
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()
